$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$encoding = [System.Text.UTF8Encoding]::new($false)
$installRoot = $PSScriptRoot
if ((Split-Path -Leaf $PSScriptRoot) -eq 'patching') {
    $installRoot = Split-Path -Parent $PSScriptRoot
}
$directory = Join-Path $installRoot 'identity'
$requestPath = Join-Path $directory 'patch-install-request.json'
$resultPath = Join-Path $directory 'patch-install-result.json'
if (-not [IO.File]::Exists($requestPath)) { return }
$request = [IO.File]::ReadAllText($requestPath) | ConvertFrom-Json
if ([IO.File]::Exists($resultPath)) { return }
if ($request.job_id -le 0 -or $request.updates.Count -lt 1 -or $request.updates.Count -gt 20) {
    throw 'Invalid patch installation request.'
}

function Set-PatchOutcome($row, [string]$status, [string]$message, $hresult) {
    $row.status = $status
    $row.message = $message.Substring(0, [Math]::Min(500, $message.Length))
    $row.hresult = $hresult
}

function Get-ResultLabel([int]$code) {
    switch ($code) {
        0 { 'Not started (0)' }
        1 { 'In progress (1)' }
        2 { 'Succeeded (2)' }
        3 { 'Succeeded with errors (3)' }
        4 { 'Failed (4)' }
        5 { 'Aborted (5)' }
        default { "Unknown result ($code)" }
    }
}

function Format-PatchHResult($value) {
    return ('0x{0:X8}' -f ([long]$value -band 4294967295))
}

$updates = @($request.updates)
$rows = @(foreach ($wanted in $updates) {
    $parsed = [Guid]::Empty
    if (-not [Guid]::TryParseExact([string]$wanted.update_id, 'D', [ref]$parsed) -or
        ($wanted.revision -isnot [int] -and $wanted.revision -isnot [long]) -or
        $wanted.revision -lt 0 -or $wanted.revision -gt [int]::MaxValue) {
        throw 'Invalid Windows Update identity.'
    }
    @{ update_id = $parsed.ToString(); revision = $wanted.revision; status = ''; message = ''; hresult = $null }
})
$reboot = $null
$mutex = [Threading.Mutex]::new($false, 'Global\HomelabRmmWindowsUpdate')
$held = $false
try {
    try { $held = $mutex.WaitOne([TimeSpan]::FromMinutes(5)) }
    catch [Threading.AbandonedMutexException] { $held = $true }
    if (-not $held) { throw 'Another RMM Windows Update operation is running.' }
    $session = New-Object -ComObject Microsoft.Update.Session
    $session.ClientApplicationID = 'Homelab RMM'
    $searcher = $session.CreateUpdateSearcher()
    $searcher.CanAutomaticallyUpgradeService = $false
    $search = $searcher.Search("IsInstalled=0 and IsHidden=0 and Type='Software'")
    if ($search.ResultCode -ne 2) { throw "Windows Update search returned result $($search.ResultCode)." }
    $available = @{}
    foreach ($update in $search.Updates) {
        $available["$($update.Identity.UpdateID):$($update.Identity.RevisionNumber)"] = $update
    }
    foreach ($row in $rows) {
        $key = "$($row.update_id):$($row.revision)"
        try {
            $update = $available[$key]
            if ($null -eq $update) {
                $installed = $searcher.Search("IsInstalled=1 and UpdateID='$($row.update_id)' and RevisionNumber=$($row.revision)")
                if ($installed.ResultCode -eq 2 -and $installed.Updates.Count -gt 0) {
                    Set-PatchOutcome $row 'already_installed' 'Windows reports this update as installed.' $null
                } else {
                    Set-PatchOutcome $row 'skipped' 'This update revision is no longer offered by Windows Update.' $null
                }
                continue
            }
            if (-not $update.EulaAccepted -or $update.InstallationBehavior.CanRequestUserInput) {
                Set-PatchOutcome $row 'skipped' 'Windows requires license acceptance or user interaction for this update.' $null
                continue
            }
            $collection = New-Object -ComObject Microsoft.Update.UpdateColl
            [void]$collection.Add($update)
            $installer = $session.CreateUpdateInstaller()
            if ($installer.IsBusy) {
                Set-PatchOutcome $row 'skipped' 'Windows Update is already installing or removing an update. Wait for it to finish and scan again.' $null
                continue
            }
            $installer.Updates = $collection
            $installer.AllowSourcePrompts = $false
            $installer.ForceQuiet = $true
            if ($installer.RebootRequiredBeforeInstallation) {
                $reboot = $true
                Set-PatchOutcome $row 'skipped' 'Windows requires a restart before this update can install.' $null
                continue
            }

            if (-not $update.IsDownloaded) {
                $downloader = $session.CreateUpdateDownloader()
                $downloader.Updates = $collection
                $downloadBatch = $downloader.Download()
                $download = $downloadBatch.GetUpdateResult(0)
                if ($download.ResultCode -ne 2 -or -not $update.IsDownloaded) {
                    $code = if ($download.HResult) { $download.HResult } else { $downloadBatch.HResult }
                    $message = "Download: $(Get-ResultLabel $download.ResultCode). Windows Update operation: $(Get-ResultLabel $downloadBatch.ResultCode), HRESULT $(Format-PatchHResult $downloadBatch.HResult)."
                    Set-PatchOutcome $row 'failed' $message $code
                    continue
                }
            }

            if ($installer.IsBusy) {
                Set-PatchOutcome $row 'skipped' 'Windows Update became busy before the installation could start. Wait for it to finish and scan again.' $null
                continue
            }
            $installBatch = $installer.Install()
            $installation = $installBatch.GetUpdateResult(0)
            if ($installation.RebootRequired -or $installBatch.RebootRequired) { $reboot = $true }
            if ($installation.ResultCode -eq 2) {
                Set-PatchOutcome $row 'installed' 'Windows Update reported a successful installation.' $installation.HResult
            } else {
                $code = if ($installation.HResult) { $installation.HResult } else { $installBatch.HResult }
                $message = "Installation: $(Get-ResultLabel $installation.ResultCode). Windows Update operation: $(Get-ResultLabel $installBatch.ResultCode), HRESULT $(Format-PatchHResult $installBatch.HResult)."
                if ($installation.ResultCode -in 0, 1 -and $installer.IsBusy) {
                    Set-PatchOutcome $row 'skipped' "$message Windows Update is busy. Wait for it to finish and scan again." $code
                } else {
                    Set-PatchOutcome $row 'failed' $message $code
                }
            }
        } catch {
            $cause = $_.Exception
            while ($cause.InnerException) { $cause = $cause.InnerException }
            $hex = Format-PatchHResult $cause.HResult
            $message = "$($cause.Message) ($hex)"
            if ($hex -eq '0x80240009') {
                Set-PatchOutcome $row 'skipped' 'Windows Update is already running an installation or removal (0x80240009).' $cause.HResult
            } elseif ($hex -eq '0x80240016') {
                Set-PatchOutcome $row 'skipped' 'Windows Update blocked installation because another operation is running or a restart is pending (0x80240016).' $cause.HResult
            } else {
                Set-PatchOutcome $row 'failed' $message $cause.HResult
            }
        }
    }
    try {
        $reboot = ($reboot -eq $true) -or [bool](New-Object -ComObject Microsoft.Update.SystemInfo).RebootRequired
    } catch { }
} catch {
    foreach ($row in $rows) {
        if (-not $row.status) { Set-PatchOutcome $row 'failed' $_.Exception.Message $_.Exception.HResult }
    }
} finally {
    if ($held) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}

$temp = Join-Path $directory ("patch-install-$PID.tmp")
try {
    $payload = @{ job_id = $request.job_id; results = $rows; reboot_required = $reboot }
    [IO.File]::WriteAllText($temp, ($payload | ConvertTo-Json -Depth 5 -Compress), $encoding)
    [IO.File]::Move($temp, $resultPath)
} finally {
    if ([IO.File]::Exists($temp)) { [IO.File]::Delete($temp) }
}
