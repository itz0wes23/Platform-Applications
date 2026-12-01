"""Persistent schema 2 scheduler. The schema 1 adapter remains in windows_schedule."""

import json
import os
import subprocess
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

if __package__:
    from . import windows_schedule as legacy
    from .patch_recurrence import ADVANCED_SCHEMA, execution_id, preview_windows, schedule_deadlines, validate_advanced
else:
    import windows_schedule as legacy
    from patch_recurrence import ADVANCED_SCHEMA, execution_id, preview_windows, schedule_deadlines, validate_advanced

LOOKBACK = timedelta(days=2)
PRIORITY = {"install": 0, "scan": 1, "patch_reboot": 2, "scheduled_reboot": 3}


@contextmanager
def patch_admission():
    import win32event

    mutex = win32event.CreateMutex(None, False, r"Global\HomelabRmmPatchLifecycle")
    try:
        acquired = win32event.WaitForSingleObject(mutex, 0) in (win32event.WAIT_OBJECT_0, win32event.WAIT_ABANDONED)
        try:
            yield acquired
        finally:
            if acquired:
                win32event.ReleaseMutex(mutex)
    finally:
        mutex.Close()


def now():
    return legacy.utcnow()


def error_message(error):
    return str(error).replace("\x00", "")[:400] or type(error).__name__


def schedule_signature(config):
    if config.get("schema") != ADVANCED_SCHEMA:
        return config
    return {
        **{key: value for key, value in config.items() if key not in ("profile_name", "windows")},
        "windows": sorted(
            ({key: value for key, value in window.items() if key != "name"} for window in config["windows"]),
            key=lambda item: item["id"],
        ),
    }


class DetectionError(ValueError):
    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


class AdvancedWindowsSchedule(legacy.WindowsSchedule):
    def sync(self, config, request):
        active_policy = self.state.get("advanced_policy") or self.state["policy"]
        payload = {
            "version": active_policy["version"], "pending_patch_reboot": self.patch_reboot_pending(),
            "scheduler_schema": ADVANCED_SCHEMA, "applied_version": active_policy["version"],
        }
        if self.state.get("apply_failure"):
            payload["apply_failure"] = self.state["apply_failure"]
        try:
            offered = request(config, "patch-policy", payload)
            self.apply(offered, active_policy)
        finally:
            self.flush_reports(config, request)

    def apply(self, offered, active_policy):
        version, configuration = offered["version"], offered["configuration"]
        if type(version) is not int or not isinstance(configuration, dict):
            raise ValueError("Invalid patch configuration received.")
        if version < active_policy["version"] or offered == active_policy:
            return
        try:
            if configuration.get("schema") == ADVANCED_SCHEMA:
                validate_advanced(configuration)
                if type(configuration.get("profile_id")) is not int or not isinstance(configuration.get("profile_name"), str):
                    raise ValueError("Missing patch profile identity.")
            elif configuration:
                ZoneInfo(configuration["timezone"])
                if configuration.get("schema", 1) != 1 or not isinstance(configuration.get("schedules"), dict):
                    raise ValueError("Unknown scheduling configuration.")
        except (ValueError, KeyError, TypeError) as error:
            self.state["apply_failure"] = {"version": version, "message": error_message(error)}
            self.save()
            return
        changed = schedule_signature(configuration) != schedule_signature(active_policy["configuration"])
        if configuration.get("schema") == ADVANCED_SCHEMA:
            self.state["advanced_policy"] = offered
            # An old executable can still read this file safely after a rollback.
            self.state["policy"] = {"version": version, "configuration": {}}
            if changed or "active_since" not in self.state:
                self.state["active_since"] = (now() + timedelta(microseconds=1)).isoformat()
        else:
            self.state.pop("advanced_policy", None)
            self.state["policy"] = offered
        self.state.pop("apply_failure", None)
        self.save()

    def stage(self, kind, status, began, **data):
        report = self.state["advanced_run"]
        report["result"]["stages"].append({
            "kind": kind, "status": status, "started_at": began.isoformat(), "finished_at": now().isoformat(), **data,
        })
        self.save()

    def queue_completed(self):
        report = self.state.get("completed_report")
        if not report:
            return
        outbox = self.directory / "patch-report-outbox"
        outbox.mkdir(exist_ok=True)
        path = outbox / (report["run_id"] + ".json")
        draft = path.with_suffix(".tmp")
        with draft.open("w", encoding="utf-8") as handle:
            json.dump(report, handle, ensure_ascii=True, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        draft.replace(path)
        del self.state["completed_report"]
        self.save()

    def flush_reports(self, config, request):
        self.queue_completed()
        super().flush_reports(config, request)
        outbox = self.directory / "patch-report-outbox"
        for path in sorted(outbox.glob("*.json"), key=lambda candidate: candidate.stat().st_mtime)[:4]:
            report = json.loads(path.read_text(encoding="utf-8"))
            try:
                if request(config, "scheduled-run", report).get("status") != "ok":
                    raise ValueError("The server did not acknowledge the scheduled result.")
            except HTTPError as error:
                if error.code not in (400, 413):
                    raise
                path.replace(path.with_suffix(".rejected"))
                self.log_error(f"Scheduled result {report['run_id']} rejected by server: HTTP {error.code}")
            else:
                path.unlink()

    def scan_stage(self, kind):
        began = now()
        try:
            script = legacy.Path(legacy.__file__).with_name("windows_patch_scan.ps1")
            snapshot = json.loads(legacy.powershell("-File", str(script), "-Scheduled", timeout=900))
            if "error" in snapshot:
                raise DetectionError(snapshot["error"], snapshot.get("error_code"))
            detected = len(snapshot["updates"])
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            self.stage(
                kind, "failed", began, message=error_message(error),
                code=getattr(error, "code", getattr(error, "returncode", None)),
            )
            if isinstance(error, TypeError):
                raise ValueError("Windows Update returned an invalid detection report.") from error
            raise
        result = self.state["advanced_run"]["result"]
        result.update(snapshot=snapshot, snapshot_at=now().isoformat())
        if kind in ("detection", "post_reboot_detection"):
            result["updates_detected"] = detected
        self.stage(kind, "succeeded", began, count=detected)
        return snapshot

    def finish(self, status, reason=""):
        run = self.state.pop("advanced_run")
        run.pop("boot_before_restart", None)
        run.update(status=status, finished_at=now().isoformat())
        if reason:
            run["result"]["message"] = reason
        if run["started_at"] and run["kind"] == "install":
            self.state["last_installation"] = [run["started_at"], run["finished_at"]]
        self.state["completed_report"] = run
        self.save()
        self.queue_completed()
        work = self.directory / "patch-occurrences" / run["run_id"]
        try:
            for filename in ("patch-install-request.json", "patch-install-result.json", "stages.jsonl"):
                (work / filename).unlink(missing_ok=True)
            if work.is_dir():
                work.rmdir()
        except OSError as error:
            self.log_error(f"Could not clean occurrence {run['run_id']}: {error_message(error)}")

    def recover_advanced(self):
        run = self.state.get("advanced_run")
        if not run:
            return True
        began = datetime.fromisoformat(run["started_at"])
        if run.get("boot_before_restart"):
            if run["boot_before_restart"] == self.boot:
                if now() - began < legacy.RUN_WINDOW:
                    return False
                self.stage("reboot_confirmation", "failed", began, message="Windows did not report a new boot.")
                self.finish("failed", "Restart was requested but no new boot was detected.")
                return True
            self.stage("reboot_confirmation", "succeeded", began, message="Windows reported a new boot.")
            if run["kind"] == "patch_reboot":
                try:
                    self.scan_stage("post_reboot_detection")
                except (OSError, ValueError, KeyError, subprocess.SubprocessError):
                    self.finish("partial", "Windows restarted, but post-reboot detection failed.")
                    return True
            self.finish("restarted")
            return True
        work = self.directory / "patch-occurrences" / run["run_id"]
        path = work / "patch-install-result.json"
        with legacy.update_lock() as available:
            if not available:
                return False
            self.read_installer_stages(run)
            if not path.is_file():
                (work / "patch-install-request.json").unlink(missing_ok=True)
        if run["kind"] == "install" and path.is_file() and run.get("maintenance_deadline"):
            self.record_installation(json.loads(path.read_text(encoding="utf-8")), run)
            return True
        self.finish("interrupted", "The dispatcher restarted before the operation result could be confirmed.")
        return True

    def read_installer_stages(self, run):
        path = self.directory / "patch-occurrences" / run["run_id"] / "stages.jsonl"
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return
        stages = run["result"]["stages"]
        for line in lines:
            try:
                stage = json.loads(line)
            except ValueError:
                continue
            if isinstance(stage, dict) and {"kind", "status", "started_at", "finished_at"} <= stage.keys() and stage not in stages:
                stages.append(stage)
        completed = {(stage["kind"], stage.get("update_id"), stage["started_at"])
                     for stage in stages if stage["status"] != "started"}
        stages[:] = [
            stage for stage in stages if stage["status"] != "started"
            or (stage["kind"], stage.get("update_id"), stage["started_at"]) not in completed
        ]

    def install_advanced(self, config, deadline):
        snapshot = self.scan_stage("detection")
        updates = [
            patch for patch in snapshot["updates"]
            if config["scope"] == "software" or patch["severity"] or any(
                category.casefold() == legacy.SECURITY_CATEGORY for category in patch["categories"]
            )
        ]
        if not updates:
            self.finish("skipped", "Fresh detection found no eligible updates.")
            return
        if now() >= deadline:
            self.finish("skipped", "The maintenance window ended during detection.")
            return
        run = self.state["advanced_run"]
        work = self.directory / "patch-occurrences" / run["run_id"]
        work.mkdir(parents=True, exist_ok=True)
        selected = updates[:20]
        run["maintenance_deadline"] = deadline.isoformat()
        run["result"]["eligible_updates"] = len(updates)
        self.save()
        (work / "patch-install-request.json").write_text(json.dumps({
            "job_id": 1, "updates": [{key: patch[key] for key in ("update_id", "revision")} for patch in selected],
        }), encoding="utf-8")
        script = legacy.Path(legacy.__file__).with_name("windows_patch_install.ps1")
        try:
            legacy.powershell(
                "-File", str(script), "-ScheduledDirectory", str(work), "-IdentityDirectory", str(self.directory),
                "-DeadlineUtc", deadline.isoformat(), "-StagePath", str(work / "stages.jsonl"), timeout=None,
            )
        finally:
            self.read_installer_stages(run)
        self.record_installation(json.loads((work / "patch-install-result.json").read_text(encoding="utf-8")), run)

    def record_installation(self, output, run):
        result = run["result"]
        titles = {
            (patch["update_id"].lower(), patch["revision"]): patch["title"]
            for patch in result["snapshot"]["updates"]
        }
        titles.update({
            (patch["update_id"].lower(), patch["revision"]): patch["title"]
            for patch in result.get("patches", [])
        })
        rows = output["results"]
        for row in rows:
            row["title"] = titles.get((row["update_id"].lower(), row["revision"]), row["update_id"])
        installed = sum(row["status"] == "installed" for row in rows)
        succeeded = installed + sum(row["status"] == "already_installed" for row in rows)
        deadline = datetime.fromisoformat(run["maintenance_deadline"])
        overrun = any(
            item["kind"] == "installation" and item["status"] != "skipped"
            and datetime.fromisoformat(item["finished_at"]) > deadline for item in result["stages"]
        )
        result.update(
            patches=rows, updates_installed=installed, updates_failed=sum(row["status"] == "failed" for row in rows),
            reboot_required=output["reboot_required"], maintenance_overrun=overrun,
            remaining=max(0, result["eligible_updates"] - len(rows)),
        )
        if not any(item["kind"] == "reboot_requirement" for item in result["stages"]):
            self.stage("reboot_requirement", "succeeded", now(), required=output["reboot_required"])
        status = ("succeeded" if succeeded == len(rows) else "partial" if succeeded
                  else "skipped" if all(row["status"] == "skipped" for row in rows) else "failed")
        performed_final_scan = any(
            item["kind"] == "post_install_detection" and item["status"] == "succeeded" for item in result["stages"]
        )
        if not performed_final_scan and (installed or any(row["status"] == "failed" for row in rows)):
            try:
                self.scan_stage("post_install_detection")
            except (OSError, ValueError, KeyError, subprocess.SubprocessError):
                if status == "succeeded":
                    status = "partial"
        self.finish(status)

    def reboot_advanced(self, kind):
        if kind == "patch_reboot" and not self.patch_reboot_pending():
            self.stage("reboot_requirement", "skipped", now(), required=False)
            self.finish("skipped", "No RMM patch installation is awaiting a reboot.")
            return
        if kind == "patch_reboot":
            self.stage("reboot_requirement", "succeeded", now(), required=True)
        with legacy.update_lock() as available:
            if not available:
                self.finish("skipped", "Windows Update is busy.")
                return
            self.state["advanced_run"]["boot_before_restart"] = self.boot
            self.save()
            self.run_system_tool("shutdown.exe", "/r", "/t", "0", "/f")

    def claim(self, policy, window, scheduled, began):
        run_id = execution_id(window, scheduled)
        self.state.setdefault("occurrences", {})[run_id] = scheduled.isoformat()
        if began:
            day = scheduled.astimezone(ZoneInfo(policy["configuration"]["timezone"])).date().isoformat()
            slots = self.state["slots"]
            slots[window["kind"]] = max(day, slots.get(window["kind"], ""))
        self.state["advanced_run"] = {
            "schema": ADVANCED_SCHEMA, "run_id": run_id, "kind": window["kind"], "window_id": window["id"],
            "profile_id": policy["configuration"]["profile_id"], "configuration_version": policy["version"],
            "scheduled_for": scheduled.isoformat(), "started_at": began.isoformat() if began else None,
            "result": {"window_name": window["name"], "profile_name": policy["configuration"]["profile_name"], "stages": []},
        }
        self.save()

    def run_due(self, stop_requested):
        self.queue_completed()
        policy = self.state.get("advanced_policy")
        if not policy and not self.state.get("advanced_run"):
            super().run_due(stop_requested)
            return
        with patch_admission() as acquired:
            if not acquired:
                if "busy_since" not in self.state:
                    self.state["busy_since"] = now().isoformat()
                    self.save()
                return
            if not self.recover_advanced() or not policy:
                return
            self.run_advanced(policy, stop_requested)
            if self.state.pop("busy_since", None):
                self.save()

    def run_advanced(self, policy, stop_requested):
        configuration = policy["configuration"]
        began = now()
        floor = max(
            datetime.fromisoformat(self.state["active_since"]), began - LOOKBACK,
            datetime.fromisoformat(self.state.get("occurrence_floor", self.state["active_since"])),
        )
        if floor.isoformat() != self.state.get("occurrence_floor"):
            self.state["occurrence_floor"] = floor.isoformat()
            self.save()
        seen = self.state.setdefault("occurrences", {})
        self.state["occurrences"] = {key: value for key, value in seen.items() if datetime.fromisoformat(value) >= floor}
        due = preview_windows(configuration, floor, began + timedelta(microseconds=1))
        due.sort(key=lambda item: (item[0], PRIORITY[item[1]["kind"]], item[1]["id"]))
        for scheduled, window in due:
            if stop_requested.is_set() or self.state.get("advanced_run"):
                break
            if execution_id(window, scheduled) in self.state["occurrences"]:
                continue
            current = now()
            end, catch_up_end = schedule_deadlines(window, scheduled)
            if current >= catch_up_end:
                self.claim(policy, window, scheduled, None)
                busy_since = self.state.get("busy_since")
                reason = (
                    "Another patch operation held admission when the window expired."
                    if busy_since and datetime.fromisoformat(busy_since) < catch_up_end else
                    "The scheduled window and any catch-up period ended before execution."
                )
                self.finish("missed", reason)
                continue
            last_install = self.state.get("last_installation")
            if last_install and window["kind"] in ("scan", "install") and (
                datetime.fromisoformat(last_install[0]) <= end and scheduled <= datetime.fromisoformat(last_install[1])
            ):
                self.claim(policy, window, scheduled, None)
                self.finish("skipped", "The occurrence overlapped a patch installation and its detection.")
                continue
            self.claim(policy, window, scheduled, current)
            try:
                if window["kind"] == "install":
                    deadline = end if current < end else min(
                        catch_up_end, current + timedelta(minutes=window["duration_minutes"]),
                    )
                    self.install_advanced(configuration, deadline)
                elif window["kind"] == "scan":
                    self.scan_stage("detection")
                    self.finish("succeeded")
                else:
                    self.reboot_advanced(window["kind"])
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                if not self.state.get("advanced_run"):
                    raise
                self.finish("failed", error_message(error))
