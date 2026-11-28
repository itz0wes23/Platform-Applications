"""Apply a signed Windows agent release over HTTPS or the configured LAN fallback."""
import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from urllib.parse import urlsplit

import pywintypes
import win32service
import win32serviceutil
from cryptography.exceptions import InvalidSignature

from release_signature import verify_manifest, version_parts
from windows_service import IDENTITY_DIR, INSTALL_DIR, SERVICE_NAME, verify_install_path


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def run_update_worker(fallback_origin):
    identity = json.loads((IDENTITY_DIR / "agent.json").read_text(encoding="utf-8"))
    server = identity["server"]
    origin = urlsplit(server)
    if origin.scheme != "https" or not origin.hostname or origin.username or origin.password or origin.path or origin.query or origin.fragment:
        raise ValueError("Agent updates require a valid HTTPS origin.")
    opener = build_opener(NoRedirect())
    active_origin = server
    key = Path(__file__).with_name("update-public-key.bin").read_bytes()

    def connect(path, report=None):
        headers = {"Authorization": f"Bearer {identity['credential']}"}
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
        if isinstance(error, HTTPError) and error.code not in (502, 503, 504):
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
        with connect(f"/api/agent/updates/{job}/result/", {"status": status, "error": error[:500]}) as response:
            response.read(8192)

    executable = INSTALL_DIR / "HomelabRmmAgent.exe"
    staged = INSTALL_DIR / "HomelabRmmAgent.next"
    backup = INSTALL_DIR / "HomelabRmmAgent.previous"
    backup_draft = INSTALL_DIR / "HomelabRmmAgent.previous.tmp"
    for path in (executable, staged, backup, backup_draft):
        verify_install_path(path)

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
        if installed_version == target and pending["agent_version"] == target:
            report("succeeded")
            return
        if installed_version == target and not backup.exists():
            raise OSError("The installed build has not checked in and no rollback copy is available.")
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
        report("installing")
        stop_agent_service()
        rollback_available = installed_version == target
        try:
            if installed_version != target:
                shutil.copyfile(executable, backup_draft)
                replace_file(backup_draft, backup)
                rollback_available = True
                replace_file(staged, executable)
            refresh_collector(executable)
            start_agent_service()
            deadline = time.monotonic() + 75
            while time.monotonic() < deadline:
                if offer()["agent_version"] == target:
                    break
                time.sleep(5)
            else:
                raise OSError("The new service did not check in within 75 seconds.")
        except Exception:
            stop_agent_service()
            try:
                if rollback_available:
                    replace_file(backup, executable)
                    refresh_collector(executable)
            finally:
                start_agent_service()
            raise
        report("succeeded")
    except (OSError, ValueError, KeyError, InvalidSignature, subprocess.SubprocessError, pywintypes.error) as error:
        report("failed", str(error).replace("\x00", "") or "Invalid release signature.")
        raise
    finally:
        staged.unlink(missing_ok=True)
        backup_draft.unlink(missing_ok=True)


def refresh_collector(executable):
    subprocess.run(
        [str(executable), "refresh-patch-collector"], check=True,
        timeout=45, creationflags=subprocess.CREATE_NO_WINDOW,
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
