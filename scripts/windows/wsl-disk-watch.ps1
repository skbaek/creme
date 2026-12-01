param(
    [ValidateSet('Install', 'InstallStartup', 'Sample', 'Alert', 'Loop', 'Status')]
    [string]$Mode = 'Status',
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$')]
    [string]$Distro = 'Ubuntu',
    [ValidateRange(1, 10000)]
    [int]$StopGiB = 50,
    [ValidateRange(2, 10001)]
    [int]$WarnGiB = 60
)

$ErrorActionPreference = 'Stop'
if ($WarnGiB -le $StopGiB) { throw 'WarnGiB must exceed StopGiB.' }
$directory = Join-Path $env:LOCALAPPDATA "Creme\WslDiskWatch\$Distro"
$statusPath = Join-Path $directory 'status.json'
$deliveredPath = Join-Path $directory 'delivered.json'
$sampler = "Creme WSL disk $Distro"
$notifier = "$sampler alert"

function Read-State([string]$Path) {
    if (Test-Path -LiteralPath $Path) {
        return [IO.File]::ReadAllText($Path) | ConvertFrom-Json
    }
}

function Save-State([string]$Path, $Value) {
    $temporary = Join-Path $directory ([Guid]::NewGuid().ToString('N') + '.tmp')
    try {
        [IO.File]::WriteAllText($temporary, ($Value | ConvertTo-Json -Depth 5 -Compress))
        if ([IO.File]::Exists($Path)) {
            [IO.File]::Replace($temporary, $Path, [NullString]::Value)
        } else {
            [IO.File]::Move($temporary, $Path)
        }
    } finally {
        [IO.File]::Delete($temporary)
    }
}

function Get-Reading {
    try {
        $entries = @(Get-ChildItem 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss' |
            Get-ItemProperty | Where-Object { $_.DistributionName -eq $Distro })
        if ($entries.Count -ne 1 -or $entries[0].Version -ne 2) {
            throw "WSL 2 registration for $Distro is missing or ambiguous."
        }
        $base = $entries[0].BasePath
        if ($base.StartsWith('\\?\')) { $base = $base.Substring(4) }
        $volume = [IO.Path]::GetPathRoot($base)
        if ($volume -notmatch '^[A-Za-z]:\\$') { throw 'Backing volume is not a drive-letter volume.' }
        $drive = [IO.DriveInfo]::new($volume)
        if (-not $drive.IsReady) { throw 'Backing volume is unavailable.' }
        $bytes = $drive.AvailableFreeSpace
        $verdict = if ($bytes -lt $StopGiB * 1GB) { 'LOW' }
                   elseif ($bytes -lt $WarnGiB * 1GB) { 'WARNING' }
                   else { 'OK' }
        return @{
            verdict = $verdict
            drive = $volume
            availableBytes = $bytes
            detail = ('{0} has {1:F2} GiB free. Stop floor {2} GiB. Warning at {3} GiB.' -f
                $volume, ($bytes / 1GB), $StopGiB, $WarnGiB)
        }
    } catch {
        return @{verdict = 'UNKNOWN'; detail = "Backing volume check failed. $($_.Exception.Message)"}
    }
}

if ($Mode -eq 'InstallStartup') {
    [void][IO.Directory]::CreateDirectory($directory)
    $installed = Join-Path $directory 'wsl-disk-watch.ps1'
    $startup = [Environment]::GetFolderPath([Environment+SpecialFolder]::Startup)
    if (-not $startup) { throw 'Windows Startup directory is unavailable.' }
    $linkPath = Join-Path $startup "Creme WSL disk $Distro.lnk"
    if (Test-Path -LiteralPath $linkPath) { throw "Startup link already exists: $linkPath" }
    Copy-Item -LiteralPath $PSCommandPath -Destination $installed
    $shell = New-Object -ComObject WScript.Shell
    $link = $shell.CreateShortcut($linkPath)
    $link.TargetPath = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $link.Arguments = '-NoProfile -WindowStyle Hidden -ExecutionPolicy RemoteSigned -File "{0}" -Mode Loop -Distro {1} -StopGiB {2} -WarnGiB {3}' -f $installed, $Distro, $StopGiB, $WarnGiB
    $link.WindowStyle = 7
    $link.Save()
    Write-Output $linkPath
    return
}

if ($Mode -eq 'Install') {
    $owner = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    foreach ($name in @($sampler, $notifier)) {
        if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
            throw "Task already exists: $name."
        }
    }
    [void][IO.Directory]::CreateDirectory($directory)
    $installed = Join-Path $directory 'wsl-disk-watch.ps1'
    Copy-Item -LiteralPath $PSCommandPath -Destination $installed
    $powerShell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $minute = New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes(1)) -RepetitionInterval (New-TimeSpan -Minutes 1)
    $logon = New-ScheduledTaskTrigger -AtLogOn -User $owner
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 1)
    $samplePrincipal = New-ScheduledTaskPrincipal -UserId $owner -LogonType S4U -RunLevel Limited
    $alertPrincipal = New-ScheduledTaskPrincipal -UserId $owner -LogonType Interactive -RunLevel Limited
    $argsBase = '-NoProfile -ExecutionPolicy RemoteSigned -File "{0}" -Distro {1} -StopGiB {2} -WarnGiB {3}' -f $installed, $Distro, $StopGiB, $WarnGiB
    $sampleAction = New-ScheduledTaskAction -Execute $powerShell -Argument "$argsBase -Mode Sample"
    $alertAction = New-ScheduledTaskAction -Execute $powerShell -Argument "$argsBase -Mode Alert"
    $sampleTask = @{TaskName = $sampler; Action = $sampleAction; Trigger = $minute; Settings = $settings; Principal = $samplePrincipal}
    $alertTask = @{TaskName = $notifier; Action = $alertAction; Trigger = @($minute, $logon); Settings = $settings; Principal = $alertPrincipal}
    [void](Register-ScheduledTask @sampleTask)
    try {
        [void](Register-ScheduledTask @alertTask)
    } catch {
        Unregister-ScheduledTask -TaskName $sampler -Confirm:$false
        throw
    }
    Start-ScheduledTask -TaskName $sampler
    return
}

function Update-Reading {
    [void][IO.Directory]::CreateDirectory($directory)
    $previous = Read-State $statusPath
    $reading = Get-Reading
    $reading.sampledUtc = [DateTimeOffset]::UtcNow.ToString('o')
    $reading.incident = $previous.incident
    if ($reading.verdict -ne 'OK' -and $reading.verdict -ne $previous.verdict) {
        $reading.incident = @{
            id = [Guid]::NewGuid().ToString('N')
            verdict = $reading.verdict
            detail = $reading.detail
        }
    }
    Save-State $statusPath $reading
}

if ($Mode -eq 'Sample') { Update-Reading; return }

if ($Mode -eq 'Status') {
    $reading = Read-State $statusPath
    if (-not $reading) { throw 'No scheduled sample has been recorded.' }
    $reading | ConvertTo-Json -Depth 5 -Compress
    return
}

function Show-Alert {
    if (-not [Environment]::UserInteractive) { return }
    $reading = Read-State $statusPath
    $incident = $reading.incident
    if (-not $reading -or ([DateTimeOffset]::UtcNow - [DateTimeOffset]::Parse($reading.sampledUtc)).TotalMinutes -gt 3) {
        $incident = @{
            id = "stale:$($reading.sampledUtc)"
            detail = 'The Windows backing-volume sampler has not reported recently. Check the sampler before continuing WSL disk work.'
        }
    }
    if ($incident -and $incident.id -ne (Read-State $deliveredPath).id) {
        $popup = New-Object -ComObject WScript.Shell
        [void]$popup.Popup($incident.detail, 45, "Creme WSL disk protection: $Distro", 48)
        Save-State $deliveredPath @{id = $incident.id}
    }
}

if ($Mode -eq 'Alert') { Show-Alert; return }

if (-not [Environment]::UserInteractive) { throw 'The Startup watcher needs a Windows desktop session.' }
$mutex = [Threading.Mutex]::new($false, "Local\Creme.WslDiskWatch.$Distro")
try {
    if (-not $mutex.WaitOne(0)) { return }
    while ($true) {
        Update-Reading
        Show-Alert
        Start-Sleep -Seconds 15
    }
} finally {
    $mutex.Dispose()
}
