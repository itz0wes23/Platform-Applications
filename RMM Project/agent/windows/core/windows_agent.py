"""Install the Windows agent, enroll a device, or send a check-in."""
import argparse
import ctypes
import getpass
import json
import os
import platform
import socket
import subprocess
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

VERSION = "0.2.28"
ENROLLMENT_TRAILER = b"HOMELAB_RMM_ENROLL_V1"
ENROLLMENT_TOKEN_LENGTH = 43
DEFAULT_HTTPS_ORIGIN = "https://rmm.home.arpa"
HTTP_FALLBACK_ORIGIN = "http://192.168.0.23:8000"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def send(origin, endpoint, secret, *, report=None):
    payload = {
        "hostname": socket.gethostname(),
        "os_version": platform.version(),
        "agent_version": VERSION,
    }
    if report is not None:
        payload = report
    fallback = origin == HTTP_FALLBACK_ORIGIN
    if not fallback and urlsplit(origin).scheme != "https":
        raise ValueError("Unexpected agent server address")
    request = Request(
        f"{origin}/api/agent/{endpoint}/",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"},
    )
    handlers = [NoRedirect()]
    if fallback:
        handlers.append(ProxyHandler({}))
    with build_opener(*handlers).open(request, timeout=20) as response:
        return json.load(response)


def send_with_fallback(origin, endpoint, secret, *, report=None):
    if report is None and endpoint in ("enroll", "check-in"):
        get_tick_count = ctypes.windll.kernel32.GetTickCount64
        get_tick_count.restype = ctypes.c_uint64
        report = {
            "hostname": socket.gethostname(),
            "os_version": platform.version(),
            "agent_version": VERSION,
            "uptime_seconds": get_tick_count() // 1000,
        }
    try:
        return send(origin, endpoint, secret, report=report), "HTTPS"
    except (URLError, TimeoutError) as error:
        if isinstance(error, HTTPError) and error.code not in (502, 503, 504):
            raise
    return send(HTTP_FALLBACK_ORIGIN, endpoint, secret, report=report), "HTTP"


def run_powershell_collector(script_name, timeout):
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = Path(__file__).with_name(script_name)
    result = subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned", "-File", str(script)],
        capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if result.returncode:
        raise ValueError(f"PowerShell exited with code {result.returncode}: {result.stderr.strip()[:350]}")
    return json.loads(result.stdout)


def report_inventory(config):
    snapshot = run_powershell_collector("windows_inventory.ps1", 90)
    send_with_fallback(config["server"], "inventory", config["credential"], report=snapshot)


def report_patch_scan(config):
    try:
        snapshot = run_powershell_collector("windows_patch_scan.ps1", 600)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        message = str(error).replace("\x00", "")[:500]
        send_with_fallback(config["server"], "patch-scan", config["credential"], report={"error": message})
        raise
    send_with_fallback(config["server"], "patch-scan", config["credential"], report=snapshot)


def upload_patch_report(config, snapshot):
    send_with_fallback(config["server"], "patch-scan", config["credential"], report=snapshot)


def poll_patch_job(config):
    response, _ = send_with_fallback(
        config["server"], "patch-scan-jobs/next", config["credential"],
        report={"dispatcher": "windows-service", "patch_install": True},
    )
    return response


def update_patch_job(config, job_id, status, **fields):
    response, _ = send_with_fallback(
        config["server"], f"patch-scan-jobs/{job_id}/status", config["credential"],
        report={"status": status, **fields},
    )
    return response


def update_install_job(config, job_id, report):
    response, _ = send_with_fallback(
        config["server"], f"patch-install-jobs/{job_id}/status", config["credential"], report=report
    )
    return response


def embedded_enrollment(executable):
    trailer_size = ENROLLMENT_TOKEN_LENGTH + len(ENROLLMENT_TRAILER)
    with executable.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        payload_offset = handle.tell() - trailer_size
        if payload_offset < 0:
            return None, None
        handle.seek(payload_offset)
        payload = handle.read(trailer_size)
    if not payload.endswith(ENROLLMENT_TRAILER):
        return None, None
    return payload[:ENROLLMENT_TOKEN_LENGTH].decode("ascii"), payload_offset


def enroll(state, origin, *, token_stdin=False, token=None):
    state.parent.mkdir(parents=True, exist_ok=True)
    if token is None:
        if token_stdin:
            token = sys.stdin.readline().strip()
        else:
            print("Enrollment token (input hidden): ", end="", flush=True, file=sys.stderr)
            token = getpass.getpass("").strip()
    if not token:
        raise ValueError("An enrollment token is required.")
    with state.open("x", encoding="utf-8") as handle:
        try:
            result, transport = send_with_fallback(origin, "enroll", token)
            json.dump({"server": origin, "credential": result["credential"]}, handle)
        except BaseException:
            handle.close()
            state.unlink()
            raise
    print(f"Enrolled device {result['device_id']} via {transport}.")


def setup(state):
    from windows_service import IDENTITY_DIR, install_service, request_elevation

    if request_elevation():
        return 0

    print(f"Homelab RMM Agent setup v{VERSION}")
    try:
        token, payload_offset = embedded_enrollment(Path(sys.executable))
        if not (IDENTITY_DIR / "agent.json").is_file() and not state.is_file():
            if token is None:
                print("Get a fresh enrollment token from the RMM dashboard.")
            try:
                enroll(state, DEFAULT_HTTPS_ORIGIN, token=token)
            except HTTPError as error:
                if token and error.code == 401:
                    raise ValueError("This enrollment download expired or was already used. Download a fresh installer.") from error
                raise
        install_service(state, payload_offset)
        result = 0
    except (Exception, KeyboardInterrupt) as error:
        print(f"Setup did not complete: {error or type(error).__name__}", file=sys.stderr)
        result = 1
    try:
        input("Press Enter to close this window.")
    except (EOFError, KeyboardInterrupt):
        pass
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=f"Homelab RMM Agent {VERSION}")
    parser.add_argument("action", nargs="?", choices=("setup", "enroll", "check-in", "inventory", "patch-scan", "install-service", "service", "update-worker", "refresh-patch-collector", "scan-dispatch", "scan-service", "watchdog-service"))
    parser.add_argument("--server", help="HTTPS origin, defaults to https://rmm.home.arpa on enrollment")
    parser.add_argument("--token-stdin", action="store_true", help="read enrollment token from standard input")
    args = parser.parse_args()
    action = args.action
    if action is None and getattr(sys, "frozen", False):
        action = "setup"
    if action is None:
        parser.error("specify an action")
    if (args.server or args.token_stdin) and action != "enroll":
        parser.error("--server and --token-stdin are only valid during enrollment")
    if platform.system() != "Windows":
        parser.exit(1, "Run this agent on Windows.\n")

    state = None
    if action not in ("service", "update-worker", "refresh-patch-collector", "scan-dispatch", "scan-service", "watchdog-service"):
        state = Path(os.environ["LOCALAPPDATA"]) / "HomelabRMM" / "agent.json"
    try:
        if action == "watchdog-service":
            from windows_service import dispatch_watchdog_service

            dispatch_watchdog_service()
            return 0
        if action == "scan-service":
            from windows_service import dispatch_scan_service

            dispatch_scan_service(poll_patch_job, update_patch_job, update_install_job)
            return 0
        if action == "scan-dispatch":
            from windows_service import read_identity, run_requested_scan

            run_requested_scan(read_identity(), poll_patch_job, update_patch_job, update_install_job)
            return 0
        if action == "refresh-patch-collector":
            from windows_service import register_patch_task

            register_patch_task(Path(sys.executable))
            return 0
        if action == "update-worker":
            from windows_updater import run_update_worker

            run_update_worker(HTTP_FALLBACK_ORIGIN, VERSION)
            return 0
        if action == "setup":
            return setup(state)
        if action == "service":
            from windows_service import dispatch_service

            dispatch_service(lambda config: send_with_fallback(
                config["server"], "check-in", config["credential"]
            ), report_inventory, upload_patch_report)
        elif action == "install-service":
            from windows_service import install_service

            _, payload_offset = embedded_enrollment(Path(sys.executable))
            install_service(state, payload_offset)
        elif action == "enroll":
            origin = (args.server or DEFAULT_HTTPS_ORIGIN).rstrip("/")
            url = urlsplit(origin)
            if url.scheme != "https" or not url.hostname or url.username or url.path or url.query or url.fragment:
                parser.error("--server must be an HTTPS origin")
            enroll(state, origin, token_stdin=args.token_stdin)
        else:
            config = json.loads(state.read_text(encoding="utf-8"))
            if action == "inventory":
                report_inventory(config)
                print("Asset inventory uploaded.")
            elif action == "patch-scan":
                report_patch_scan(config)
                print("Windows patch scan uploaded.")
            else:
                _, transport = send_with_fallback(config["server"], "check-in", config["credential"])
                print(f"Check-in successful via {transport}.")
    except HTTPError as error:
        parser.exit(1, f"Server returned HTTP {error.code}.\n")
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"{error}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
