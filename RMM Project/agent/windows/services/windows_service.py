"""Install and run the Homelab RMM Windows service."""
import ctypes
import filecmp
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

import pythoncom
import pywintypes
import servicemanager
import win32event
import win32security
import win32service
import win32serviceutil
import win32ts
from win32com.client import Dispatch

SERVICE_NAME = "HomelabRmmAgent"
PATCH_TASK_NAME = "Homelab RMM Patch Discovery"
PATCH_INSTALL_TASK_NAME = "Homelab RMM Patch Installation"
PATCH_TASK_ACCESS = "D:P(A;;GA;;;SY)(A;;GA;;;BA)"
SCAN_DISPATCH_TASK_NAME = "Homelab RMM Scan Requests"
SCAN_SERVICE_NAME = "HomelabRmmScanDispatcher"
WATCHDOG_SERVICE_NAME = "HomelabRmmWatchdog"
SETUP_MUTEX = r"Global\HomelabRmmServiceSetup"
UPDATER_TASK_NAME = "Homelab RMM Agent Updater"
SERVICE_ACCOUNT = r"NT AUTHORITY\LocalService"
INSTALL_DIR = Path(os.environ["ProgramFiles"]) / "Homelab RMM"
IDENTITY_DIR = INSTALL_DIR / "identity"
AGENT_EXE = "HomelabRmmAgent.exe"
UPDATER_EXE = "HomelabRmmUpdater.exe"
DISPATCHER_EXE = "HomelabRmmDiscoveryService.exe"
WATCHDOG_EXE = "HomelabRmmWatchdog.exe"
INTERVAL_SECONDS = 60
INVENTORY_INTERVAL_SECONDS = 24 * 60 * 60
INVENTORY_RETRY_SECONDS = 5 * 60


def verify_install_path(path):
    if os.path.lexists(path) and path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"Installation path is a reparse point: {path}")


def run_system_tool(tool, *arguments):
    system_directory = Path(os.environ["SystemRoot"]) / "System32"
    subprocess.run([str(system_directory / tool), *map(str, arguments)], check=True)


def request_elevation(action="setup"):
    if ctypes.windll.shell32.IsUserAnAdmin():
        return False
    run_as = ctypes.windll.shell32.ShellExecuteW
    run_as.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
                       ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_int)
    run_as.restype = ctypes.c_void_p
    # A one-file app must extract as the elevated user instead of reusing
    # the original user's temporary bundle.
    previous = os.environ.get("PYINSTALLER_RESET_ENVIRONMENT")
    os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    try:
        result = run_as(None, "runas", sys.executable, action, None, 1)
    finally:
        if previous is None:
            os.environ.pop("PYINSTALLER_RESET_ENVIRONMENT", None)
        else:
            os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = previous
    if not result or result <= 32:
        ctypes.windll.user32.MessageBoxW(None, "Administrator approval is required for this action.",
                                         "Homelab RMM Agent", 0x10)
    return True


def uninstall_service(local_identity):
    verify_install_path(INSTALL_DIR)
    if Path(sys.executable).resolve().is_relative_to(INSTALL_DIR.resolve()):
        raise ValueError("Run uninstall from a copy of the agent outside Program Files.")
    with service_setup_lock(0) as acquired:
        if not acquired:
            raise ValueError("Wait for the agent setup or update to finish before uninstalling.")
        pythoncom.CoInitialize()
        try:
            scheduler = Dispatch("Schedule.Service")
            scheduler.Connect()
            folder = scheduler.GetFolder("\\")
            task_names = {PATCH_TASK_NAME, PATCH_INSTALL_TASK_NAME, SCAN_DISPATCH_TASK_NAME, UPDATER_TASK_NAME}
            tasks = [(task, task.Enabled) for task in folder.GetTasks(1) if task.Name in task_names]
            for task, _ in tasks:
                task.Enabled = False
            active_task = next((task.Name for task, _ in tasks if task.GetInstances(0).Count), None)
            if active_task:
                for task, enabled in tasks:
                    task.Enabled = enabled
                raise ValueError(f"Wait for {active_task} to finish before uninstalling.")
            for name in (WATCHDOG_SERVICE_NAME, SCAN_SERVICE_NAME, SERVICE_NAME):
                try:
                    status = win32serviceutil.QueryServiceStatus(name)[1]
                except pywintypes.error as error:
                    if error.winerror == 1060:
                        continue
                    raise
                if status not in (win32service.SERVICE_STOPPED, win32service.SERVICE_STOP_PENDING):
                    win32serviceutil.StopService(name)
                win32serviceutil.WaitForServiceStatus(name, win32service.SERVICE_STOPPED, 60)
                win32serviceutil.RemoveService(name)
            for task in folder.GetTasks(1):
                if task.Name in task_names:
                    folder.DeleteTask(task.Name, 0)
            if INSTALL_DIR.exists():
                shutil.rmtree(INSTALL_DIR)
            local_identity.unlink(missing_ok=True)
        finally:
            pythoncom.CoUninitialize()


def copy_agent(source, destination, payload_offset):
    if payload_offset is None:
        shutil.copyfile(source, destination)
        return
    with source.open("rb") as original, destination.open("wb") as installed:
        remaining = payload_offset
        while remaining:
            chunk = original.read(min(remaining, 1024 * 1024))
            if not chunk:
                raise OSError("Installer executable ended before its enrollment trailer.")
            installed.write(chunk)
            remaining -= len(chunk)


def component_directory(name, *, organized):
    verify_install_path(INSTALL_DIR)
    directory = INSTALL_DIR / name if organized else INSTALL_DIR
    verify_install_path(directory)
    directory.mkdir(exist_ok=True)
    return directory


def refresh_bundled_script(name, *, organized):
    if not ctypes.windll.shell32.IsUserAnAdmin():
        raise ValueError("Administrator approval is required to refresh the patch collector.")
    script = component_directory("patching", organized=organized) / name
    draft = script.with_suffix(".tmp")
    for path in (script, draft):
        verify_install_path(path)
    shutil.copyfile(Path(__file__).with_name(script.name), draft)
    os.replace(draft, script)
    return script


def register_patch_task(source, payload_offset=None, *, describe_agent=True, organized=None):
    if organized is None:
        # A legacy updater still replaces the executable at the root. Keep its
        # layout until elevated setup can switch all registered paths together.
        organized = source.parent != INSTALL_DIR
    script = refresh_bundled_script("windows_patch_scan.ps1", organized=organized)
    scheduler = Dispatch("Schedule.Service")
    scheduler.Connect()
    definition = scheduler.NewTask(0)
    definition.RegistrationInfo.Description = "Discover Windows software updates and store the scan locally."
    definition.Principal.UserId = "SYSTEM"
    definition.Principal.LogonType = 5  # TASK_LOGON_SERVICE_ACCOUNT
    definition.Settings.StartWhenAvailable = True
    definition.Settings.DisallowStartIfOnBatteries = False
    definition.Settings.StopIfGoingOnBatteries = False
    definition.Settings.ExecutionTimeLimit = "PT12M"
    definition.Settings.RestartCount = 3
    definition.Settings.RestartInterval = "PT15M"
    definition.Settings.MultipleInstances = 2  # TASK_INSTANCES_IGNORE_NEW
    definition.Triggers.Create(8)  # TASK_TRIGGER_BOOT
    daily = definition.Triggers.Create(2)  # TASK_TRIGGER_DAILY
    daily.StartBoundary = (datetime.now() + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S")
    daily.DaysInterval = 1
    action = definition.Actions.Create(0)  # TASK_ACTION_EXEC
    action.Path = str(Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe")
    action.Arguments = f'-NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File "{script}" -SaveForAgent'
    task = scheduler.GetFolder("\\").RegisterTaskDefinition(
        PATCH_TASK_NAME, definition, 6, "SYSTEM", None, 5
    )
    task.SetSecurityDescriptor(PATCH_TASK_ACCESS, 0)
    register_patch_install_task(scheduler, organized=organized)
    install_scan_service(scheduler, source, payload_offset, organized=organized)
    install_managed_service(
        source, payload_offset, WATCHDOG_SERVICE_NAME, "Homelab RMM Watchdog",
        component_directory("watchdog", organized=organized) / WATCHDOG_EXE, "watchdog-service",
        "Restarts stopped Homelab RMM services and respects agent upgrades.",
    )
    if describe_agent:
        describe_agent_service()
    return task


def register_patch_install_task(scheduler, *, organized):
    script = refresh_bundled_script("windows_patch_install.ps1", organized=organized)
    definition = scheduler.NewTask(0)
    definition.RegistrationInfo.Description = "Install selected Windows Update revisions from the protected RMM request file."
    definition.Principal.UserId = "SYSTEM"
    definition.Principal.LogonType = 5
    definition.Settings.DisallowStartIfOnBatteries = False
    definition.Settings.StopIfGoingOnBatteries = False
    definition.Settings.MultipleInstances = 2
    definition.Settings.ExecutionTimeLimit = "PT2H"
    action = definition.Actions.Create(0)
    action.Path = str(Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe")
    action.Arguments = f'-NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File "{script}"'
    task = scheduler.GetFolder("\\").RegisterTaskDefinition(
        PATCH_INSTALL_TASK_NAME, definition, 6, "SYSTEM", None, 5
    )
    task.SetSecurityDescriptor(PATCH_TASK_ACCESS, 0)


@contextmanager
def pause_update_task():
    scheduler = Dispatch("Schedule.Service")
    scheduler.Connect()
    folder = scheduler.GetFolder("\\")
    updater = None
    for task in folder.GetTasks(0):
        if task.Name in (PATCH_TASK_NAME, PATCH_INSTALL_TASK_NAME) and task.GetInstances(0).Count:
            raise OSError("A Windows patch task is active. Try setup again when it finishes.")
        if task.Name == UPDATER_TASK_NAME:
            updater = task
    if updater is None:
        yield scheduler
        return
    enabled = updater.Enabled
    updater.Enabled = False
    try:
        if updater.GetInstances(0).Count:
            raise OSError("An agent update is already in progress. Try setup again when it finishes.")
        yield scheduler
    except Exception:
        updater.Enabled = enabled
        raise


def install_update_worker(scheduler, source, payload_offset):
    executable = component_directory("updater", organized=True) / UPDATER_EXE
    staged = executable.with_suffix(".install-next")
    for path in (executable, staged):
        verify_install_path(path)
    if not executable.exists() or not executable.samefile(source):
        try:
            copy_agent(source, staged, payload_offset)
            os.replace(staged, executable)
        finally:
            staged.unlink(missing_ok=True)

    register_repeating_task(
        scheduler, UPDATER_TASK_NAME, executable, "update-worker",
        "Poll the RMM server for signed releases and upgrade the Windows agent.", "PT10M",
    )


def install_managed_service(source, payload_offset, name, display_name, executable, action, description):
    verify_install_path(executable)
    try:
        status = win32serviceutil.QueryServiceStatus(name)[1]
    except pywintypes.error as error:
        if error.winerror != 1060:
            raise
        status = None

    draft = executable.with_suffix(".next")
    verify_install_path(draft)
    try:
        copy_agent(source, draft, payload_offset)
        if not executable.is_file() or not filecmp.cmp(draft, executable, shallow=False):
            if status not in (None, win32service.SERVICE_STOPPED):
                if status != win32service.SERVICE_STOP_PENDING:
                    win32serviceutil.StopService(name)
                win32serviceutil.WaitForServiceStatus(name, win32service.SERVICE_STOPPED, 60)
                status = win32service.SERVICE_STOPPED
            deadline = time.monotonic() + 15
            while True:
                try:
                    os.replace(draft, executable)
                    break
                except PermissionError:
                    if time.monotonic() >= deadline:
                        if status == win32service.SERVICE_STOPPED:
                            win32serviceutil.StartService(name)
                        raise
                    time.sleep(0.5)
    finally:
        draft.unlink(missing_ok=True)

    command = f'"{executable}" {action}'
    if status is None:
        run_system_tool("sc.exe", "create", name, "binPath=", command,
                        "start=", "auto", "obj=", "LocalSystem",
                        "DisplayName=", display_name)
    else:
        run_system_tool("sc.exe", "config", name, "binPath=", command,
                        "start=", "auto", "obj=", "LocalSystem")
    run_system_tool("sc.exe", "failure", name, "reset=", "86400",
                    "actions=", "restart/5000/restart/15000/restart/60000")
    if status != win32service.SERVICE_RUNNING and status != win32service.SERVICE_START_PENDING:
        win32serviceutil.StartService(name)
    win32serviceutil.WaitForServiceStatus(name, win32service.SERVICE_RUNNING, 30)
    run_system_tool("sc.exe", "description", name, description)


def install_scan_service(scheduler, source, payload_offset, *, organized):
    install_managed_service(
        source, payload_offset, SCAN_SERVICE_NAME, "Homelab RMM Scan Dispatcher",
        component_directory("patching", organized=organized) / DISPATCHER_EXE, "scan-service",
        "Receives RMM scan and patch requests and starts the Windows tasks.",
    )
    for task in scheduler.GetFolder("\\").GetTasks(0):
        if task.Name == SCAN_DISPATCH_TASK_NAME:
            task.Enabled = False
            break


def register_repeating_task(scheduler, name, executable, command, description, execution_limit):
    definition = scheduler.NewTask(0)
    definition.RegistrationInfo.Description = description
    definition.Principal.UserId = "SYSTEM"
    definition.Principal.LogonType = 5
    definition.Settings.StartWhenAvailable = True
    definition.Settings.DisallowStartIfOnBatteries = False
    definition.Settings.StopIfGoingOnBatteries = False
    definition.Settings.ExecutionTimeLimit = execution_limit
    definition.Settings.MultipleInstances = 2
    daily = definition.Triggers.Create(2)
    daily.StartBoundary = (datetime.now() + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%S")
    daily.DaysInterval = 1
    daily.Repetition.Interval = "PT1M"
    daily.Repetition.Duration = "P1D"
    action = definition.Actions.Create(0)
    action.Path = str(executable)
    action.Arguments = command
    scheduler.GetFolder("\\").RegisterTaskDefinition(name, definition, 6, "SYSTEM", None, 5)


def install_service(source_state, payload_offset=None):
    if not getattr(sys, "frozen", False):
        raise ValueError("Install the service from the packaged Windows executable.")
    if not ctypes.windll.shell32.IsUserAnAdmin():
        raise ValueError("Open PowerShell as Administrator before installing the service.")

    with service_setup_lock(30000) as acquired:
        if not acquired:
            raise OSError("Another RMM service setup is in progress.")
        with pause_update_task() as scheduler:
            apply_service_setup(scheduler, source_state, payload_offset)


def installed_agent_command():
    manager = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_CONNECT)
    try:
        service = win32service.OpenService(manager, SERVICE_NAME, win32service.SERVICE_QUERY_CONFIG)
        try:
            return win32service.QueryServiceConfig(service)[3]
        finally:
            service.Close()
    finally:
        manager.Close()


def apply_service_setup(scheduler, source_state, payload_offset):
    verify_install_path(INSTALL_DIR)
    INSTALL_DIR.mkdir(exist_ok=True)
    verify_install_path(IDENTITY_DIR)
    IDENTITY_DIR.mkdir(exist_ok=True)
    run_system_tool(
        "icacls.exe", IDENTITY_DIR, "/inheritance:r", "/grant:r",
        "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F", "*S-1-5-19:(OI)(CI)RX",
    )
    executable = component_directory("agent", organized=True) / AGENT_EXE
    identity = IDENTITY_DIR / "agent.json"
    for path in (executable, identity):
        verify_install_path(path)
    config_path = identity if identity.exists() else source_state
    config = json.loads(config_path.read_text(encoding="utf-8"))
    if not config.get("server") or not config.get("credential"):
        raise ValueError("The agent enrollment file is incomplete.")
    previous_command = None
    try:
        status = win32serviceutil.QueryServiceStatus(SERVICE_NAME)[1]
        previous_command = installed_agent_command()
    except pywintypes.error as error:
        if error.winerror != 1060:
            raise
        status = None
    source = Path(sys.executable)
    replace_executable = not executable.exists() or not executable.samefile(source)
    staged = executable.with_suffix(".install-next")
    previous = executable.with_suffix(".install-previous")
    for path in (staged, previous):
        verify_install_path(path)

    # Finish task registration before stopping a working Windows service.
    if not identity.exists():
        identity.write_text(json.dumps(config), encoding="utf-8")
    patch_task = register_patch_task(source, payload_offset, describe_agent=status is not None, organized=True)

    had_executable = executable.is_file()
    replaced = False
    try:
        if replace_executable:
            copy_agent(source, staged, payload_offset)
            if had_executable:
                shutil.copyfile(executable, previous)
        if status not in (None, win32service.SERVICE_STOPPED):
            if status != win32service.SERVICE_STOP_PENDING:
                win32serviceutil.StopService(SERVICE_NAME)
            win32serviceutil.WaitForServiceStatus(SERVICE_NAME, win32service.SERVICE_STOPPED, 60)

        if replace_executable:
            deadline = time.monotonic() + 15
            while True:
                try:
                    os.replace(staged, executable)
                    break
                except PermissionError as error:
                    if getattr(error, "winerror", None) not in (5, 32) or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.5)
            replaced = True

        command = f'"{executable}" service'
        if status is None:
            run_system_tool("sc.exe", "create", SERVICE_NAME, "binPath=", command,
                            "start=", "auto", "obj=", SERVICE_ACCOUNT,
                            "DisplayName=", "Homelab RMM Agent")
        else:
            run_system_tool("sc.exe", "config", SERVICE_NAME, "binPath=", command,
                            "start=", "auto", "obj=", SERVICE_ACCOUNT)
        run_system_tool("sc.exe", "failure", SERVICE_NAME, "reset=", "86400",
                        "actions=", "restart/5000/restart/15000/restart/60000")
        describe_agent_service()
        if win32serviceutil.QueryServiceStatus(SERVICE_NAME)[1] != win32service.SERVICE_RUNNING:
            win32serviceutil.StartService(SERVICE_NAME)
        win32serviceutil.WaitForServiceStatus(SERVICE_NAME, win32service.SERVICE_RUNNING, 30)
        install_update_worker(scheduler, source, payload_offset)
    except Exception:
        if previous_command is not None:
            current_status = win32serviceutil.QueryServiceStatus(SERVICE_NAME)[1]
            if current_status != win32service.SERVICE_STOPPED:
                if current_status != win32service.SERVICE_STOP_PENDING:
                    win32serviceutil.StopService(SERVICE_NAME)
                win32serviceutil.WaitForServiceStatus(SERVICE_NAME, win32service.SERVICE_STOPPED, 60)
            if replaced and had_executable:
                os.replace(previous, executable)
            run_system_tool("sc.exe", "config", SERVICE_NAME, "binPath=", previous_command)
            win32serviceutil.StartService(SERVICE_NAME)
        raise
    else:
        previous.unlink(missing_ok=True)
    finally:
        staged.unlink(missing_ok=True)
    archive_flat_install_files()
    patch_task.Run("")
    print("Homelab RMM Agent service installed and running. Patch discovery task started.")


def archive_flat_install_files():
    names = (
        AGENT_EXE, UPDATER_EXE, DISPATCHER_EXE, WATCHDOG_EXE,
        "HomelabRmmScanDispatcher.exe", "HomelabRmmAgent.previous",
        "windows_patch_scan.ps1", "windows_patch_install.ps1",
    )
    for name in names:
        source = INSTALL_DIR / name
        if not source.is_file():
            continue
        try:
            verify_install_path(source)
            archive = component_directory("legacy", organized=True)
            destination = archive / name
            if destination.exists():
                print(f"Left legacy file in place because an archived copy exists: {source}")
                continue
            source.rename(destination)
        except (OSError, ValueError) as error:
            print(f"Could not archive legacy file {source}: {error}")


def install_failure_rows(updates, error):
    return [
        {**update, "status": "failed", "message": error[:500], "hresult": None}
        for update in updates
    ]


def prepare_install_request(job, request_path):
    from uuid import UUID

    if type(job["id"]) is not int or job["id"] < 1:
        raise ValueError("Invalid patch installation job ID.")
    updates = job["updates"]
    if not isinstance(updates, list) or not 1 <= len(updates) <= 20:
        raise ValueError("Invalid patch installation selection.")
    normalized = []
    for update in updates:
        if not isinstance(update, dict) or set(update) != {"update_id", "revision"}:
            raise ValueError("Invalid Windows Update identity.")
        if type(update["revision"]) is not int or not 0 <= update["revision"] <= 2147483647:
            raise ValueError("Invalid Windows Update revision.")
        normalized.append({"update_id": str(UUID(update["update_id"])), "revision": update["revision"]})
    draft = request_path.with_suffix(".tmp")
    verify_install_path(draft)
    try:
        draft.write_text(json.dumps({"job_id": job["id"], "updates": normalized}), encoding="utf-8")
        os.replace(draft, request_path)
    finally:
        draft.unlink(missing_ok=True)


def handle_install_request(config, discovery, installer, job, update_install):
    request_path = IDENTITY_DIR / "patch-install-request.json"
    result_path = IDENTITY_DIR / "patch-install-result.json"
    for path in (request_path, result_path):
        verify_install_path(path)
    if installer.State in (2, 4):
        return True
    if result_path.is_file():
        result = json.loads(result_path.read_text(encoding="utf-8"))
        job_id = result.pop("job_id")
        update_install(config, job_id, result)
        for row in result["results"]:
            servicemanager.LogInfoMsg(
                f"Patch install {job_id}: {row['update_id']} revision {row['revision']} "
                f"{row['status']} (HRESULT {row['hresult']}): {row['message']}"
            )
        request_path.unlink(missing_ok=True)
        result_path.unlink()
        if discovery.State not in (2, 4):
            discovery.Run(None)
        return True
    if not job:
        request_path.unlink(missing_ok=True)
        return False
    if discovery.State in (2, 4):
        return True

    job_id = job["id"]
    if request_path.is_file():
        request = json.loads(request_path.read_text(encoding="utf-8"))
        if request["job_id"] == job_id:
            servicemanager.LogErrorMsg(f"Patch install {job_id} stopped without a result.")
            update_install(config, job_id, {
                "results": install_failure_rows(job["updates"], "The Windows installation task stopped without a result. Scan before retrying."),
                "reboot_required": None,
            })
            request_path.unlink()
            discovery.Run(None)
            return True

    response = update_install(config, job_id, {"status": "running"})
    if response["status"] != "running":
        return True
    try:
        prepare_install_request(job, request_path)
        installer.Run(None)
        servicemanager.LogInfoMsg(f"Patch install {job_id} started with {len(job['updates'])} updates.")
    except (OSError, ValueError, TypeError, KeyError, pywintypes.error, pywintypes.com_error) as error:
        update_install(config, job_id, {
            "results": install_failure_rows(job["updates"], str(error).replace("\x00", "")),
            "reboot_required": None,
        })
        request_path.unlink(missing_ok=True)
        raise
    return True


def run_requested_scan(config, poll_job, update_job, update_install):
    pythoncom.CoInitialize()
    try:
        scheduler = Dispatch("Schedule.Service")
        scheduler.Connect()
        folder = scheduler.GetFolder("\\")
        task = folder.GetTask(PATCH_TASK_NAME)
        installer = folder.GetTask(PATCH_INSTALL_TASK_NAME)
        if not installer.Enabled:
            raise ValueError("The Windows installation task is disabled.")
        if not task.Enabled:
            raise ValueError("The Windows discovery task is disabled.")

        offer = poll_job(config)
        if handle_install_request(config, task, installer, offer.get("patch_install_job"), update_install):
            return
        job_id = offer.get("patch_scan_job")
        if type(job_id) is not int or job_id < 1 or task.State in (2, 4):
            return
        try:
            saved = json.loads((IDENTITY_DIR / "patch-scan.json").read_text(encoding="utf-8"))
            baseline = saved.get("scan_id")
        except (FileNotFoundError, ValueError, AttributeError):
            baseline = None
        claimed = update_job(config, job_id, "running", baseline=baseline)
        if not claimed.get("claimed"):
            return
        try:
            task.Run(None)
            servicemanager.LogInfoMsg(f"Patch scan job {job_id} started.")
        except (pywintypes.error, pywintypes.com_error) as error:
            message = f"Could not start the Windows discovery task: {error}".replace("\x00", "")
            update_job(config, job_id, "failed", error=message[:500])
            raise
    finally:
        pythoncom.CoUninitialize()


def describe_agent_service():
    run_system_tool("sc.exe", "description", SERVICE_NAME,
                    "Reports device health, inventory, and Windows Update scan results to RMM.")


@contextmanager
def service_setup_lock(timeout_ms):
    security = pywintypes.SECURITY_ATTRIBUTES()
    security.SECURITY_DESCRIPTOR = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        "D:P(A;;GA;;;SY)(A;;GA;;;BA)", win32security.SDDL_REVISION_1,
    )
    mutex = win32event.CreateMutex(security, False, SETUP_MUTEX)
    try:
        result = win32event.WaitForSingleObject(mutex, timeout_ms)
        acquired = result in (win32event.WAIT_OBJECT_0, win32event.WAIT_ABANDONED)
        try:
            yield acquired
        finally:
            if acquired:
                win32event.ReleaseMutex(mutex)
    finally:
        mutex.Close()


def watchdog_tick(folder, retries):
    now = time.monotonic()
    for name in (SERVICE_NAME, SCAN_SERVICE_NAME):
        delay, retry_at = retries.get(name, (15, 0))
        try:
            status = win32serviceutil.QueryServiceStatus(name)[1]
            if status == win32service.SERVICE_RUNNING:
                retries.pop(name, None)
                continue
            if status != win32service.SERVICE_STOPPED or now < retry_at:
                continue
            # Existing updater binaries run under this task and stop services deliberately.
            try:
                updater = folder.GetTask(UPDATER_TASK_NAME)
            except pywintypes.com_error as error:
                if error.hresult != -2147024894:  # HRESULT_FROM_WIN32(ERROR_FILE_NOT_FOUND)
                    raise
            else:
                if updater.State in (2, 4):
                    return
            retries[name] = (min(delay * 2, 300), now + delay)
            win32serviceutil.StartService(name)
            servicemanager.LogInfoMsg(f"{WATCHDOG_SERVICE_NAME} requested a restart of {name}.")
        except (pywintypes.error, pywintypes.com_error, OSError) as error:
            if now >= retry_at:
                retries[name] = (min(delay * 2, 300), now + delay)
                servicemanager.LogErrorMsg(f"{WATCHDOG_SERVICE_NAME} could not recover {name}: {error}")


def dispatch_watchdog_service():
    from threading import Event

    class WatchdogService(win32serviceutil.ServiceFramework):
        _svc_name_ = WATCHDOG_SERVICE_NAME
        _svc_display_name_ = "Homelab RMM Watchdog"

        def __init__(self, args):
            super().__init__(args)
            self.stop_requested = Event()

        def SvcStop(self):
            self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
            self.stop_requested.set()

        def SvcDoRun(self):
            retries = {}
            pythoncom.CoInitialize()
            try:
                scheduler = Dispatch("Schedule.Service")
                scheduler.Connect()
                folder = scheduler.GetFolder("\\")
                while not self.stop_requested.is_set():
                    with service_setup_lock(0) as acquired:
                        if acquired:
                            watchdog_tick(folder, retries)
                    self.stop_requested.wait(10)
            finally:
                pythoncom.CoUninitialize()

    host_service(WatchdogService)


def run_patch_schedule(stop_requested, request):
    from advanced_patch_schedule import AdvancedWindowsSchedule

    scheduler = None
    next_sync = 0
    while not stop_requested.is_set():
        try:
            if scheduler is None:
                scheduler = AdvancedWindowsSchedule(IDENTITY_DIR, run_system_tool, servicemanager.LogErrorMsg)
                next_sync = 0
            if time.monotonic() >= next_sync:
                try:
                    scheduler.sync(read_identity(), request)
                except (OSError, KeyError, ValueError) as error:
                    servicemanager.LogErrorMsg(f"Patch schedule sync failed: {error}")
                next_sync = time.monotonic() + INTERVAL_SECONDS
            scheduler.run_due(stop_requested)
        except (OSError, KeyError, ValueError, subprocess.SubprocessError, pywintypes.error) as error:
            servicemanager.LogErrorMsg(f"Patch schedule failed: {error}")
            scheduler = None
        stop_requested.wait(5)


def dispatch_scan_service(poll_job, update_job, update_install, claim_reboot, report_reboot, schedule_request):
    from threading import Event, Thread

    class ScanDispatcher(win32serviceutil.ServiceFramework):
        _svc_name_ = SCAN_SERVICE_NAME
        _svc_display_name_ = "Homelab RMM Scan Dispatcher"

        def __init__(self, args):
            super().__init__(args)
            self.stop_requested = Event()

        def SvcStop(self):
            self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING, waitHint=45000)
            self.stop_requested.set()

        def SvcDoRun(self):
            Thread(
                target=run_patch_schedule, args=(self.stop_requested, schedule_request), daemon=True,
            ).start()
            Thread(
                target=process_reboots, args=(self.stop_requested, claim_reboot, report_reboot), daemon=True,
            ).start()
            while not self.stop_requested.is_set():
                try:
                    run_requested_scan(read_identity(), poll_job, update_job, update_install)
                except (OSError, ValueError, KeyError, pywintypes.error, pywintypes.com_error) as error:
                    servicemanager.LogErrorMsg(f"{SCAN_SERVICE_NAME} polling failed: {error}")
                self.stop_requested.wait(INTERVAL_SECONDS)

    host_service(ScanDispatcher)


def read_identity():
    return json.loads((IDENTITY_DIR / "agent.json").read_text(encoding="utf-8"))


def process_reboots(stop_requested, claim, report):
    while not stop_requested.is_set():
        try:
            config = read_identity()
            offer = claim(config)
            job_id = offer["job"]
            if job_id is not None:
                def update(status):
                    report(config, job_id, status)

                try:
                    mode = offer["mode"]
                    if mode not in ("force", "polite-forced", "polite"):
                        raise ValueError("Invalid restart mode.")
                    outcome = reboot_windows(
                        mode, before_restart=lambda: prepare_remote_restart(update), stop_requested=stop_requested,
                    )
                    if outcome in ("declined", "failed", "no_session", "no_response", "busy"):
                        update(outcome)
                except (OSError, ValueError, KeyError, subprocess.SubprocessError, pywintypes.error, pywintypes.com_error) as error:
                    servicemanager.LogErrorMsg(f"Restart job {job_id} failed: {error}")
                    update("failed")
        except (OSError, ValueError, KeyError) as error:
            servicemanager.LogErrorMsg(f"Restart dispatcher failed: {error}")
        stop_requested.wait(INTERVAL_SECONDS)


def prepare_remote_restart(update):
    pythoncom.CoInitialize()
    try:
        scheduler = Dispatch("Schedule.Service")
        scheduler.Connect()
        tasks = scheduler.GetFolder("\\").GetTasks(1)
        maintenance_tasks = (PATCH_TASK_NAME, PATCH_INSTALL_TASK_NAME, UPDATER_TASK_NAME)
        if any(task.Name in maintenance_tasks and task.GetInstances(0).Count for task in tasks):
            return False
        update("restart_requested")
        return True
    finally:
        pythoncom.CoUninitialize()


def reboot_prompt_session(console_session):
    sessions = win32ts.WTSEnumerateSessions(win32ts.WTS_CURRENT_SERVER_HANDLE, 1, 0)
    active = []
    for session in sessions:
        session_id = session["SessionId"]
        if session_id and session["State"] == win32ts.WTSActive:
            username = win32ts.WTSQuerySessionInformation(
                win32ts.WTS_CURRENT_SERVER_HANDLE, session_id, win32ts.WTSUserName,
            )
            if username:
                active.append(session_id)
    return console_session if console_session in active else min(active, default=None)


def reboot_windows(mode, *, before_restart=None, stop_requested=None):
    from ctypes import wintypes
    console_session = ctypes.windll.kernel32.WTSGetActiveConsoleSessionId
    console_session.restype = wintypes.DWORD
    send_message = ctypes.WinDLL("wtsapi32", use_last_error=True).WTSSendMessageW
    send_message.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, wintypes.DWORD,
        wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), wintypes.BOOL,
    )
    send_message.restype = wintypes.BOOL

    force = mode != "polite"
    if mode != "force":
        deadline = time.monotonic() + (7200 if force else 120)
        while time.monotonic() < deadline:
            if stop_requested is not None and stop_requested.is_set():
                return "failed"
            remaining = deadline - time.monotonic()
            wait = max(1, int(remaining / 2 if force else remaining))
            remind_at = time.monotonic() + wait
            session = reboot_prompt_session(console_session())
            if session is not None:
                message = "Restart Windows now? Save your work before selecting Yes."
                if force:
                    message += (
                        f" Windows will restart in at most {int(remaining / 60 + 1)} minutes."
                        f" Select No to ask again in {wait} seconds."
                    )
                title = "Homelab RMM maintenance"
                response = wintypes.DWORD()
                shown = send_message(
                    None, session, title, len(title.encode("utf-16-le")),
                    message, len(message.encode("utf-16-le")), 0x124, wait,
                    ctypes.byref(response), True,
                )
                if not shown:
                    servicemanager.LogErrorMsg(f"Reboot prompt failed: Windows error {ctypes.get_last_error()}.")
                if shown and response.value == 6:
                    break
                if not force:
                    return "declined" if shown and response.value == 7 else "no_response"
            if not force:
                print("No signed-in Windows session was available for the restart prompt.")
                return "no_session"
            if session is None or not shown:
                remind_at = min(remind_at, time.monotonic() + 30)
            delay = max(0, min(remind_at, deadline) - time.monotonic())
            if stop_requested is None:
                time.sleep(delay)
            elif stop_requested.wait(delay):
                return "failed"
    if stop_requested is not None and stop_requested.is_set():
        return "failed"
    from advanced_patch_schedule import patch_admission
    from windows_schedule import update_lock

    with patch_admission() as admitted, update_lock() as update_idle:
        if not admitted or not update_idle:
            if before_restart is None:
                print("Windows Update is busy. Try again after patch work completes.")
            return "busy"
        if before_restart is not None and not before_restart():
            return "busy"
        servicemanager.LogInfoMsg(f"Windows restart requested ({mode}).")
        arguments = ["/r", "/t", "0"]
        if force:
            arguments.append("/f")
        run_system_tool("shutdown.exe", *arguments)
    return "restart_requested"


def dispatch_service(check_in, report_inventory, upload_patch_report):
    from threading import Event, Thread

    class AgentService(win32serviceutil.ServiceFramework):
        _svc_name_ = SERVICE_NAME
        _svc_display_name_ = "Homelab RMM Agent"

        def __init__(self, args):
            super().__init__(args)
            self.stop_requested = Event()

        def SvcStop(self):
            self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING, waitHint=45000)
            self.stop_requested.set()

        def scan_loop(self, name, report, retry_seconds):
            while not self.stop_requested.is_set():
                try:
                    report(read_identity())
                except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
                    servicemanager.LogErrorMsg(f"{SERVICE_NAME} {name} failed: {error}")
                    delay = retry_seconds
                else:
                    delay = INVENTORY_INTERVAL_SECONDS
                self.stop_requested.wait(delay)

        def patch_upload_loop(self):
            last_report = None
            report_path = IDENTITY_DIR / "patch-scan.json"
            while not self.stop_requested.is_set():
                try:
                    report = report_path.read_text(encoding="utf-8")
                    if report != last_report:
                        snapshot = json.loads(report)
                        upload_patch_report(read_identity(), snapshot)
                        last_report = report
                        if snapshot.get("error"):
                            servicemanager.LogErrorMsg(f"Patch scan {snapshot.get('scan_id')} failed: {snapshot['error']}")
                        else:
                            servicemanager.LogInfoMsg(
                                f"Patch scan {snapshot.get('scan_id')} uploaded. "
                                f"Available updates: {len(snapshot.get('updates', []))}."
                            )
                except FileNotFoundError:
                    pass
                except (OSError, ValueError, KeyError) as error:
                    servicemanager.LogErrorMsg(f"{SERVICE_NAME} patch upload failed: {error}")
                self.stop_requested.wait(INTERVAL_SECONDS)

        def SvcDoRun(self):
            Thread(target=self.scan_loop, args=("inventory", report_inventory, INVENTORY_RETRY_SECONDS), daemon=True).start()
            Thread(target=self.patch_upload_loop, daemon=True).start()
            interval = INTERVAL_SECONDS
            while not self.stop_requested.is_set():
                try:
                    check_in(read_identity())
                except (OSError, ValueError, KeyError) as error:
                    servicemanager.LogErrorMsg(f"{SERVICE_NAME} check-in failed: {error}")
                    interval = min(interval * 2, 300)
                else:
                    interval = INTERVAL_SECONDS
                self.stop_requested.wait(interval)

    host_service(AgentService)


def host_service(service_class):
    servicemanager.Initialize()
    servicemanager.PrepareToHostSingle(service_class)
    servicemanager.StartServiceCtrlDispatcher()
