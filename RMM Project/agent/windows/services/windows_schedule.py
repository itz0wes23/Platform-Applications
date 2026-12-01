"""Run the last saved patch policy and upload results after reconnection."""
import json
import os
import subprocess
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

SCHEDULE_ORDER = ("scan", "install", "scheduled_reboot", "patch_reboot")
SECURITY_CATEGORY = "security updates"
RUN_WINDOW = timedelta(minutes=15)


def utcnow():
    return datetime.now(UTC)


def due_slot(schedule, now, zone):
    local = now.astimezone(zone)
    if local.weekday() not in schedule["days"]:
        return None
    hour, minute = map(int, schedule["time"].split(":"))
    scheduled = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    instant = scheduled.astimezone(UTC)
    if instant.astimezone(zone).replace(tzinfo=None) != scheduled.replace(tzinfo=None):
        return None
    if timedelta(0) <= now - instant < RUN_WINDOW:
        return local.date().isoformat()
    return None


def powershell(*arguments, timeout):
    executable = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run(
        [str(executable), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned", *arguments],
        capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if result.returncode:
        raise ValueError(result.stderr.strip()[:400] or f"PowerShell exited with code {result.returncode}.")
    return result.stdout.strip()


@contextmanager
def update_lock():
    import win32event

    mutex = win32event.CreateMutex(None, False, r"Global\HomelabRmmWindowsUpdate")
    try:
        acquired = win32event.WaitForSingleObject(mutex, 0) in (win32event.WAIT_OBJECT_0, win32event.WAIT_ABANDONED)
        try:
            yield acquired
        finally:
            if acquired:
                win32event.ReleaseMutex(mutex)
    finally:
        mutex.Close()


class WindowsSchedule:
    def __init__(self, identity_directory, run_system_tool, log_error):
        self.directory = identity_directory
        self.state_file = identity_directory / "patch-policy-state.json"
        self.marker = identity_directory / "patch-reboot-boot.txt"
        self.run_system_tool = run_system_tool
        self.log_error = log_error
        self.boot = powershell(
            "-Command", "(Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToUniversalTime().Ticks",
            timeout=20,
        )
        if not self.boot.isdecimal():
            raise ValueError("Windows boot time is unavailable.")
        try:
            self.state = json.loads(self.state_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.state = {"policy": {"version": 0, "configuration": {}}, "slots": {}, "reports": [], "active": None}
        self.recover()

    def save(self):
        draft = self.state_file.with_suffix(".tmp")
        with draft.open("w", encoding="utf-8") as handle:
            json.dump(self.state, handle, ensure_ascii=True, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        draft.replace(self.state_file)

    def complete(self, status, result, finished=None):
        report = self.state["active"]
        self.state["reports"].append({
            **{key: report[key] for key in ("run_id", "kind", "started_at")},
            "finished_at": (finished or utcnow()).isoformat(), "status": status, "result": result,
        })
        self.state["active"] = None
        self.save()

    def recover(self):
        active = self.state["active"]
        if active is None:
            return
        if active.get("boot_before_restart") and active["boot_before_restart"] != self.boot:
            boot_time = datetime(1, 1, 1, tzinfo=UTC) + timedelta(microseconds=int(self.boot) // 10)
            self.complete("restarted", {"message": "Windows restarted."}, max(boot_time, datetime.fromisoformat(active["started_at"])))
        else:
            self.complete("failed", {"message": "The dispatcher restarted before this run finished."})

    def sync(self, config, request):
        policy = request(config, "patch-policy", {
            "version": self.state["policy"]["version"], "pending_patch_reboot": self.patch_reboot_pending(),
        })
        if type(policy["version"]) is not int or not isinstance(policy["configuration"], dict):
            raise ValueError("Invalid patch policy received.")
        if policy["version"] >= self.state["policy"]["version"] and policy != self.state["policy"]:
            configuration = policy["configuration"]
            if configuration:
                ZoneInfo(configuration["timezone"])
            self.state["policy"] = policy
            self.save()
        self.flush_reports(config, request)

    def flush_reports(self, config, request):
        for _ in range(min(4, len(self.state["reports"]))):
            report = self.state["reports"][0]
            try:
                if request(config, "scheduled-run", report).get("status") != "ok":
                    raise ValueError("The server did not acknowledge the scheduled result.")
            except HTTPError as error:
                if error.code not in (400, 413):
                    raise
                rejected = self.directory / "scheduled-reports-rejected.jsonl"
                with rejected.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(report) + "\n")
                self.log_error(f"Scheduled result {report['run_id']} rejected by server: HTTP {error.code}")
            self.state["reports"].pop(0)
            self.save()

    def scan(self):
        script = Path(__file__).with_name("windows_patch_scan.ps1")
        snapshot = json.loads(powershell("-File", str(script), "-Scheduled", timeout=900))
        if "error" in snapshot:
            raise ValueError(snapshot["error"])
        return snapshot

    def install(self, scope):
        snapshot = self.scan()
        available = [
            patch for patch in snapshot["updates"]
            if scope == "software" or patch["severity"] or any(
                category.casefold() == SECURITY_CATEGORY for category in patch["categories"]
            )
        ]
        if not available:
            self.complete("skipped", {"message": "No eligible updates found."})
            return
        patches = available[:20]
        identities = [{key: patch[key] for key in ("update_id", "revision")} for patch in patches]
        with tempfile.TemporaryDirectory(prefix="scheduled-install-", dir=self.directory) as directory:
            work = Path(directory)
            (work / "patch-install-request.json").write_text(
                json.dumps({"job_id": 1, "updates": identities}), encoding="utf-8",
            )
            script = Path(__file__).with_name("windows_patch_install.ps1")
            powershell("-File", str(script), "-ScheduledDirectory", directory,
                       "-IdentityDirectory", str(self.directory), timeout=7200)
            output = json.loads((work / "patch-install-result.json").read_text(encoding="utf-8"))
        patch_titles = {(item["update_id"].lower(), item["revision"]): item["title"] for item in patches}
        rows = output["results"]
        for row in rows:
            row["title"] = patch_titles[(row["update_id"].lower(), row["revision"])]
        completed = sum(row["status"] in ("installed", "already_installed") for row in rows)
        if completed == len(rows):
            status = "succeeded"
        elif completed:
            status = "partial"
        elif all(row["status"] == "skipped" for row in rows):
            status = "skipped"
        else:
            status = "failed"
        self.complete(status, {
            "patches": rows, "reboot_required": output["reboot_required"],
            "message": f"{len(available) - len(patches)} additional eligible updates remain outside this run's 20-patch limit."
            if len(available) > len(patches) else "",
        })

    def patch_reboot_pending(self):
        try:
            return self.marker.read_text(encoding="utf-8").strip() == self.boot
        except FileNotFoundError:
            return False

    def restart(self, kind):
        if kind == "patch_reboot" and not self.patch_reboot_pending():
            self.complete("skipped", {"message": "No RMM patch installation is awaiting a reboot."})
            return
        with update_lock() as acquired:
            if not acquired:
                self.complete("skipped", {"message": "Windows Update is busy."})
                return
            self.state["active"]["boot_before_restart"] = self.boot
            self.save()
            self.run_system_tool("shutdown.exe", "/r", "/t", "0", "/f")

    def run_due(self, stop_requested):
        config = self.state["policy"]["configuration"]
        active = self.state["active"]
        if active and active.get("boot_before_restart") and utcnow() - datetime.fromisoformat(active["started_at"]) > RUN_WINDOW:
            self.complete("failed", {"message": "Windows did not restart after the shutdown request."})
        if not config or self.state["active"] is not None:
            return
        zone = ZoneInfo(config["timezone"])
        for kind in SCHEDULE_ORDER:
            if stop_requested.is_set():
                return
            schedule = config["schedules"].get(kind)
            day = due_slot(schedule, utcnow(), zone) if schedule else None
            if day is None or self.state["slots"].get(kind, "") >= day:
                continue
            self.state["slots"][kind] = day
            self.state["active"] = {"kind": kind, "run_id": f"{kind}:{day}", "started_at": utcnow().isoformat()}
            self.save()
            try:
                if kind == "scan":
                    self.complete("succeeded", {"snapshot": self.scan()})
                elif kind == "install":
                    self.install(config["scope"])
                else:
                    self.restart(kind)
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                self.complete("failed", {"message": str(error).replace("\x00", "")[:500]})
            if self.state["active"] is not None:
                return
