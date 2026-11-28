param([switch]$SaveForAgent)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

function Convert-Update($update) {
    @{
        update_id = [string]$update.Identity.UpdateID
        revision = [int]$update.Identity.RevisionNumber
        title = [string]$update.Title
        kb = @($update.KBArticleIDs | ForEach-Object { "KB$_" })
        categories = @($update.Categories | ForEach-Object { [string]$_.Name })
        severity = [string]$update.MsrcSeverity
    }
}

function Get-RegistryRebootSignal([string]$Path) {
    try { return [bool](Test-Path -LiteralPath $Path -ErrorAction Stop) }
    catch { return $null }
}

function Get-SoftwareUpdates($searcher, [string]$Criteria) {
    $result = $searcher.Search($Criteria)
    if ($result.ResultCode -ne 2) {
        throw "Windows Update search did not succeed (result code $($result.ResultCode))."
    }
    return $result.Updates
}

function Get-AvailableSoftwareUpdates {
    $session = New-Object -ComObject Microsoft.Update.Session
    $session.ClientApplicationID = 'Homelab RMM'
    $searcher = $session.CreateUpdateSearcher()
    $searcher.CanAutomaticallyUpgradeService = $false
    $available = @(foreach ($update in (Get-SoftwareUpdates $searcher "IsInstalled=0 and IsHidden=0 and Type='Software'")) {
        Convert-Update $update
    })
    $searcher.IncludePotentiallySupersededUpdates = $true
    $installed = @(foreach ($update in (Get-SoftwareUpdates $searcher "IsInstalled=1 and Type='Software'")) {
        Convert-Update $update
    })

    $dates = @{}
    if ($installed.Count) {
        try {
            $needed = @{}
            foreach ($update in $installed) { $needed[$update.update_id] = $true }
            $total = $searcher.GetTotalHistoryCount()
            for ($start = 0; $start -lt $total -and $needed.Count -gt 0; $start += 250) {
                $count = [Math]::Min(250, $total - $start)
                foreach ($event in $searcher.QueryHistory($start, $count)) {
                    $id = [string]$event.UpdateIdentity.UpdateID
                    if ($event.ResultCode -eq 2 -and $event.Operation -in 1, 2 -and $needed.ContainsKey($id)) {
                        if ($event.Operation -eq 1) {
                            $dates[$id] = [DateTime]::SpecifyKind([DateTime]$event.Date, [DateTimeKind]::Utc).ToString('o')
                        }
                        $needed.Remove($id)
                    }
                }
            }
        } catch {
            # Installed updates can still be reported if Windows history is unavailable.
        }
    }
    foreach ($update in $installed) { $update.installed_at = $dates[$update.update_id] }

    $reboot = $null
    try { $reboot = [bool](New-Object -ComObject Microsoft.Update.SystemInfo).RebootRequired }
    catch { }
    @{
        updates = $available
        installed = $installed
        reboot = @{
            windows_update_api = $reboot
            component_servicing = Get-RegistryRebootSignal 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending'
            windows_update_registry = Get-RegistryRebootSignal 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired'
        }
    }
}

if (-not $SaveForAgent) {
    Get-AvailableSoftwareUpdates | ConvertTo-Json -Depth 5 -Compress
    return
}

$failed = $false
$mutex = [Threading.Mutex]::new($false, 'Global\HomelabRmmWindowsUpdate')
$held = $false
try {
    try { $held = $mutex.WaitOne(0) }
    catch [Threading.AbandonedMutexException] { $held = $true }
    if (-not $held) { return }
    $report = Get-AvailableSoftwareUpdates
} catch {
    $failed = $true
    $message = $_.Exception.Message
    $report = @{ error = $message.Substring(0, [Math]::Min(500, $message.Length)) }
} finally {
    if ($held) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
$report.scanned_at = [DateTime]::UtcNow.ToString('o')
$report.scan_id = [Guid]::NewGuid().ToString()
$installRoot = $PSScriptRoot
if ((Split-Path -Leaf $PSScriptRoot) -eq 'patching') {
    $installRoot = Split-Path -Parent $PSScriptRoot
}
$directory = Join-Path $installRoot 'identity'
$destination = Join-Path $directory 'patch-scan.json'
$temporary = Join-Path $directory ("patch-scan-$PID.tmp")
try {
    [IO.File]::WriteAllText($temporary, ($report | ConvertTo-Json -Depth 5 -Compress), [Console]::OutputEncoding)
    if ([IO.File]::Exists($destination)) {
        [IO.File]::Replace($temporary, $destination, [NullString]::Value)
    } else {
        [IO.File]::Move($temporary, $destination)
    }
} finally {
    if ([IO.File]::Exists($temporary)) { [IO.File]::Delete($temporary) }
}
if ($failed) { exit 1 }
