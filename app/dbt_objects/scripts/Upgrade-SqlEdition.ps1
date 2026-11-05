<#
.SYNOPSIS
  Moves an expired SQL Server 2025 Enterprise Evaluation instance (error 17051) to the free Enterprise Developer edition.

.DESCRIPTION
  Mounts the Enterprise Developer ISO (download it with SQL2025-SSEI-EntDev.exe /ACTION=Download /MEDIATYPE=ISO),
  runs setup /ACTION=EditionUpgrade on the instance, starts its service and unmounts the ISO. Data is kept.
  An expired evaluation cannot start, so setup's Engine_SqlEngineHealthCheck rule (service restartable) always
  fails; Microsoft documents skipping that rule for edition upgrades (/SkipRules=Engine_SqlEngineHealthCheck).
  Needs an elevated PowerShell (Windows shows the UAC prompt). Progress goes to the log file.

.EXAMPLE
  Start-Process powershell -Verb RunAs -ArgumentList '-NoProfile -ExecutionPolicy Bypass -File .\Upgrade-SqlEdition.ps1'
#>
param(
    [string]$IsoPath = 'C:\SQLMedia\SQLServer2025-x64-ENU-EntDev.iso',
    [string]$Instance = 'MSSQLSERVER',
    [string]$LogPath = "$env:TEMP\sql_edition_upgrade.log"
)

"start $(Get-Date -Format s)" | Out-File $LogPath -Encoding utf8
try {
    if (-not (Get-DiskImage -ImagePath $IsoPath).Attached) {
        Mount-DiskImage -ImagePath $IsoPath -ErrorAction Stop | Out-Null
    }
    $drive = $null
    for ($i = 0; $i -lt 30 -and -not $drive; $i++) {
        Start-Sleep -Seconds 1
        $drive = (Get-DiskImage -ImagePath $IsoPath | Get-Volume -ErrorAction SilentlyContinue).DriveLetter
    }
    if (-not $drive) { throw "the ISO has no drive letter" }
    "mounted at ${drive}:" | Out-File $LogPath -Append -Encoding utf8
    $arguments = '/Q', '/ACTION=EditionUpgrade', "/INSTANCENAME=$Instance", '/IACCEPTSQLSERVERLICENSETERMS', '/SUPPRESSPRIVACYSTATEMENTNOTICE',
        '/SkipRules=Engine_SqlEngineHealthCheck'
    $setup = Start-Process -FilePath "${drive}:\setup.exe" -ArgumentList $arguments -Wait -PassThru -WindowStyle Hidden
    "setup exit $($setup.ExitCode)" | Out-File $LogPath -Append -Encoding utf8
    $service = if ($Instance -eq 'MSSQLSERVER') { 'MSSQLSERVER' } else { "MSSQL`$$Instance" }
    Start-Service -Name $service -ErrorAction Continue
    "service $((Get-Service $service).Status)" | Out-File $LogPath -Append -Encoding utf8
} catch {
    "error $($_.Exception.Message)" | Out-File $LogPath -Append -Encoding utf8
} finally {
    Dismount-DiskImage -ImagePath $IsoPath -ErrorAction SilentlyContinue | Out-Null
    "end $(Get-Date -Format s)" | Out-File $LogPath -Append -Encoding utf8
}
