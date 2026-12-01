"""Apply a signed Windows agent release over HTTPS or the configured LAN fallback."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from urllib.parse import urlsplit

import pywintypes
import servicemanager
import win32service
import win32serviceutil
from cryptography.exceptions import InvalidSignature

from win32com.client import Dispatch

from release_signature import verify_manifest, version_parts
from windows_service import (
    AGENT_EXE, IDENTITY_DIR, INSTALL_DIR, PATCH_INSTALL_TASK_NAME, PATCH_TASK_NAME,
    SCAN_SERVICE_NAME, SERVICE_NAME, UPDATER_EXE, UPDATER_TASK_NAME, WATCHDOG_SERVICE_NAME,
    component_directory, register_repeating_task, verify_install_path,
)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def run_update_worker(default_https_origin, fallback_origin, updater_version):
    identity = json.loads((IDENTITY_DIR / "agent.json").read_text(encoding="utf-8"))
    server = identity["server"]
    origin = urlsplit(server)
    if (origin.scheme not in ("http", "https") or not origin.hostname or origin.username is not None
            or origin.password is not None or origin.path or origin.query or origin.fragment):
        raise ValueError("Agent updates require a valid HTTP or HTTPS origin.")
    handlers = [NoRedirect()]
    if origin.scheme == "http":
        handlers.append(ProxyHandler({}))
    opener = build_opener(*handlers)
    active_origin = server
    key = Path(__file__).with_name("update-public-key.bin").read_bytes()

    def connect(path, report=None):
        headers = {"Authorization": f"Bearer {identity['credential']}"}
        headers["X-RMM-Updater-Version"] = updater_version
        data = None
        if report is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(report).encode()
        return opener.open(Request(active_origin + path, headers=headers, data=data), timeout=15)

    def offer():
        with connect("/api/agent/update-offer/") as response:
            return json.loads(response.read(8192))

    try:
        pending = offer()
    except (URLError, TimeoutError) as error:
        if server != default_https_origin or (isinstance(error, HTTPError) and error.code not in (502, 503, 504)):
            raise
        active_origin = fallback_origin
        opener = build_opener(NoRedirect(), ProxyHandler({}))
        pending = offer()
    job = pending["job"]
    if job is None:
        return
    if type(job) is not int or job < 1:
        raise ValueError("Invalid agent update job.")

    def report(status, error=""):
        detail = f": {error[:500]}" if error else ""
        if status == "failed":
            servicemanager.LogErrorMsg(f"Agent update {job} {status}{detail}")
        else:
            servicemanager.LogInfoMsg(f"Agent update {job} {status}{detail}")
        with connect(f"/api/agent/updates/{job}/result/", {"status": status, "error": error[:500]}) as response:
            response.read(8192)

    running_updater = Path(sys.executable)
    directory = INSTALL_DIR / "agent"
    updater_directory = component_directory("updater", organized=True)
    receipt = updater_directory / "pending-update.json"
    receipt_draft = receipt.with_suffix(".tmp")
    for path in (receipt, receipt_draft, running_updater):
        verify_install_path(path)
    verify_install_path(INSTALL_DIR)
    verify_install_path(directory)
    executable = directory / AGENT_EXE
    staged = executable.with_suffix(".next")
    backup = executable.with_suffix(".previous")
    backup_draft = executable.with_suffix(".previous.tmp")
    for path in (executable, staged, backup, backup_draft):
        verify_install_path(path)

    step = "verifying the signed release"
    applied = False
    try:
        manifest = verify_manifest(pending["release"], key)
        target = manifest["version"]
        version_output = subprocess.check_output(
            [str(executable), "--version"], text=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW
        ).strip()
        prefix = "Homelab RMM Agent "
        if not version_output.startswith(prefix):
            raise ValueError("The installed executable did not report its version.")
        installed_version = version_output[len(prefix):]
        if version_parts(target) < version_parts(installed_version):
            raise ValueError("Release is older than the installed agent.")
        if receipt.is_file():
            confirmation = json.loads(receipt.read_text(encoding="utf-8"))
            if (
                confirmation["job"] == job
                and confirmation["sha256"] == manifest["sha256"]
                and confirmation["updater"] == str(running_updater)
            ):
                step = "verifying the replacement updater"
                try:
                    verify_digest(running_updater, manifest)
                    verify_digest(executable, manifest)
                    verify_components()
                    if not fresh_check_in(pending, target, confirmation["last_seen"]):
                        raise OSError("The replacement agent has not checked in.")
                except Exception as error:
                    try:
                        configure_updater_task(Path(confirmation["previous_updater"]))
                        outcome = restore_agent(executable, backup, backup_draft, backup.is_file())
                    except Exception as rollback_error:
                        outcome = f"Rollback failed: {rollback_error}"
                    receipt.unlink(missing_ok=True)
                    raise OSError(f"{error}. {outcome}") from error
                applied = True
                report("succeeded")
                receipt.unlink(missing_ok=True)
                return

        step = "downloading and verifying the signed release"
        checksum = hashlib.sha256()
        length = 0
        with connect(f"/api/agent/updates/{job}/download/") as response, staged.open("wb") as file:
            while chunk := response.read(256 * 1024):
                length += len(chunk)
                if length > manifest["size"]:
                    raise ValueError("Release exceeds its signed size.")
                checksum.update(chunk)
                file.write(chunk)
        if length != manifest["size"] or checksum.hexdigest() != manifest["sha256"]:
            raise ValueError("Release digest or length does not match its signature.")
        step = "staging the replacement updater"
        replacement_dir = (
            component_directory("updater/alternate", organized=True)
            if running_updater.parent == updater_directory else updater_directory
        )
        next_updater = replacement_dir / UPDATER_EXE
        updater_draft = next_updater.with_suffix(".next")
        for path in (next_updater, updater_draft):
            verify_install_path(path)
        try:
            shutil.copyfile(staged, updater_draft)
            replace_file(updater_draft, next_updater)
        finally:
            updater_draft.unlink(missing_ok=True)

        report("installing")
        step = "stopping the current agent"
        stop_agent_service()
        rollback_available = installed_version == target and backup.is_file()
        try:
            if installed_version != target:
                step = "saving and replacing the agent executable"
                shutil.copyfile(executable, backup_draft)
                replace_file(backup_draft, backup)
                rollback_available = True
            replace_file(staged, executable)
            step = "registering services and patch tasks"
            refresh_collector(executable)
            step = "starting and verifying Windows services and tasks"
            start_agent_service()
            verify_components()
            step = "waiting for a fresh check-in"
            deadline = time.monotonic() + 75
            while time.monotonic() < deadline:
                if fresh_check_in(offer(), target, pending["last_seen"]):
                    break
                time.sleep(5)
            else:
                raise OSError("The new agent did not check in within 75 seconds.")

            step = "switching the updater scheduled task"
            receipt_draft.write_text(json.dumps({
                "job": job, "sha256": manifest["sha256"], "updater": str(next_updater),
                "last_seen": pending["last_seen"], "previous_updater": str(running_updater),
            }), encoding="utf-8")
            replace_file(receipt_draft, receipt)
            configure_updater_task(next_updater)
            # The replacement reports success on its first run.
        except Exception as error:
            receipt.unlink(missing_ok=True)
            try:
                outcome = restore_agent(executable, backup, backup_draft, rollback_available)
            except Exception as rollback_error:
                outcome = f"Rollback failed: {rollback_error}"
            raise OSError(f"{error}. {outcome}") from error
    except (OSError, ValueError, KeyError, InvalidSignature, subprocess.SubprocessError,
            pywintypes.error, pywintypes.com_error) as error:
        if not applied:
            message = str(error).replace("\x00", "") or "Invalid release signature."
            report("failed", f"{step}: {message}")
        raise
    finally:
        staged.unlink(missing_ok=True)
        backup_draft.unlink(missing_ok=True)
        receipt_draft.unlink(missing_ok=True)


def configure_updater_task(executable):
    verify_install_path(executable)
    if not executable.is_file():
        raise OSError("The updater executable is missing.")
    scheduler = Dispatch("Schedule.Service")
    scheduler.Connect()
    register_repeating_task(
        scheduler, UPDATER_TASK_NAME, executable, "update-worker",
        "Poll the RMM server for signed releases and upgrade the Windows agent.", "PT10M",
    )


def restore_agent(executable, backup, backup_draft, rollback_available):
    stop_agent_service()
    try:
        if rollback_available:
            shutil.copyfile(backup, backup_draft)
            replace_file(backup_draft, executable)
            refresh_collector(executable)
    finally:
        start_agent_service()
    return "Previous agent restarted." if rollback_available else "Agent restarted. No older build was available."


def fresh_check_in(offer, target, baseline):
    seen = offer["last_seen"]
    return bool(
        offer["agent_version"] == target and seen
        and (baseline is None or datetime.fromisoformat(seen) > datetime.fromisoformat(baseline))
    )


def verify_digest(path, manifest):
    with path.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    if digest != manifest["sha256"]:
        raise ValueError(f"{path.name} does not match the signed release.")


def verify_components():
    for name in (SERVICE_NAME, SCAN_SERVICE_NAME, WATCHDOG_SERVICE_NAME):
        if win32serviceutil.QueryServiceStatus(name)[1] != win32service.SERVICE_RUNNING:
            raise OSError(f"Windows service {name} is not running.")
    scheduler = Dispatch("Schedule.Service")
    scheduler.Connect()
    folder = scheduler.GetFolder("\\")
    for name in (PATCH_TASK_NAME, PATCH_INSTALL_TASK_NAME, UPDATER_TASK_NAME):
        if not folder.GetTask(name).Enabled:
            raise OSError(f"Scheduled task {name} is disabled.")


def refresh_collector(executable):
    subprocess.run(
        [str(executable), "refresh-patch-collector"], check=True,
        timeout=180, creationflags=subprocess.CREATE_NO_WINDOW,
    )


def replace_file(source, target):
    deadline = time.monotonic() + 15
    while True:
        try:
            os.replace(source, target)
            return
        except PermissionError as error:
            if getattr(error, "winerror", None) not in (5, 32) or time.monotonic() >= deadline:
                raise
            time.sleep(0.5)


def stop_agent_service():
    state = win32serviceutil.QueryServiceStatus(SERVICE_NAME)[1]
    if state != win32service.SERVICE_STOPPED:
        if state != win32service.SERVICE_STOP_PENDING:
            win32serviceutil.StopService(SERVICE_NAME)
        win32serviceutil.WaitForServiceStatus(SERVICE_NAME, win32service.SERVICE_STOPPED, 60)


def start_agent_service():
    if win32serviceutil.QueryServiceStatus(SERVICE_NAME)[1] != win32service.SERVICE_RUNNING:
        win32serviceutil.StartService(SERVICE_NAME)
    win32serviceutil.WaitForServiceStatus(SERVICE_NAME, win32service.SERVICE_RUNNING, 30)
