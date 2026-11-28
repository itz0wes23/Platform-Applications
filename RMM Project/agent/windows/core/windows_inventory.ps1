$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$os = Get-CimInstance Win32_OperatingSystem
$computer = Get-CimInstance Win32_ComputerSystem
$bios = Get-CimInstance Win32_BIOS
$board = Get-CimInstance Win32_BaseBoard

$cpus = @(Get-CimInstance Win32_Processor | ForEach-Object {
    @{ name = $_.Name; cores = $_.NumberOfCores; logical = $_.NumberOfLogicalProcessors }
})
$disks = @(Get-CimInstance Win32_LogicalDisk -Filter 'DriveType=3' | ForEach-Object {
    @{ drive = $_.DeviceID; size_gib = [math]::Round($_.Size / 1GB, 2); free_gib = [math]::Round($_.FreeSpace / 1GB, 2) }
})
$memory = @(Get-CimInstance Win32_PhysicalMemory | ForEach-Object {
    @{ slot = $_.DeviceLocator; capacity_gib = [math]::Round($_.Capacity / 1GB, 2); speed = $_.Speed }
})
$uninstallPaths = @(
    'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*'
    'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*'
)
$apps = @(Get-ItemProperty -Path $uninstallPaths -ErrorAction SilentlyContinue |
    Where-Object { $_.DisplayName -and $_.SystemComponent -ne 1 } |
    Sort-Object DisplayName, DisplayVersion, Publisher -Unique |
    ForEach-Object { @{ name = $_.DisplayName; version = $_.DisplayVersion; publisher = $_.Publisher } })
$printers = @(Get-CimInstance Win32_Printer -ErrorAction SilentlyContinue | ForEach-Object {
    @{ name = $_.Name; driver = $_.DriverName; port = $_.PortName }
})

@{
    os = @{ edition = $os.Caption; version = $os.Version; build = $os.BuildNumber; architecture = $os.OSArchitecture }
    hardware = @{
        manufacturer = $computer.Manufacturer; model = $computer.Model
        ram_gib = [math]::Round($computer.TotalPhysicalMemory / 1GB, 2)
        board = $board.Product; bios = $bios.SMBIOSBIOSVersion
    }
    cpus = $cpus
    disks = $disks
    memory = $memory
    apps = $apps
    printers = $printers
} | ConvertTo-Json -Depth 5 -Compress
