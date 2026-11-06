<#
.SYNOPSIS
  Runs the Ignite reconciliation dbt project against SQL Server (erp), Neon (neon) or both.

.DESCRIPTION
  Uses the dbt virtual environment in %LOCALAPPDATA%\IgniteAutopilot\dbt-venv. Neon's connection comes from
  Key Vault (AUTOPILOT-DATABASE-URL, read with the signed-in Azure CLI) into environment variables of this
  process only; nothing is written to disk or printed. SQL Server uses Windows authentication.

.EXAMPLE
  .\run_dbt.ps1                       # dbt build on erp and neon
  .\run_dbt.ps1 -Target erp           # only SQL Server
  .\run_dbt.ps1 -Target erp -Command "run-operation crear_procedimientos_erp"
  .\run_dbt.ps1 -Command "docs generate"
  .\run_dbt.ps1 -Language es          # report values in Spanish (English is the default)
#>
param(
    [ValidateSet('erp', 'neon', 'all')][string]$Target = 'all',
    [string]$Command = 'build',
    [ValidateSet('en', 'es')][string]$Language = 'en',
    [string]$Vault = 'kvigniteautopilot'
)
$ErrorActionPreference = 'Stop'
$dbt = Join-Path $env:LOCALAPPDATA 'IgniteAutopilot\dbt-venv\Scripts\dbt.exe'
if (-not (Test-Path $dbt)) { throw "dbt is not installed: create $dbt (pip install dbt-core dbt-sqlserver dbt-postgres)" }
Set-Location $PSScriptRoot

$targets = if ($Target -eq 'all') { @('erp', 'neon') } else { @($Target) }
if ('neon' -in $targets -and -not $env:DBT_NEON_HOST) {
    $url = az keyvault secret show --vault-name $Vault --name AUTOPILOT-DATABASE-URL --query value -o tsv 2>$null
    if (-not $url) { throw "Neon URL not available: sign in with 'az login' (Key Vault $Vault)" }
    $uri = [Uri]($url -replace '^postgres(ql)?://', 'https://')
    $user, $password = $uri.UserInfo.Split(':', 2)
    $env:DBT_NEON_HOST = $uri.Host
    $env:DBT_NEON_USER = [Uri]::UnescapeDataString($user)
    $env:DBT_NEON_PASSWORD = [Uri]::UnescapeDataString($password)
    $env:DBT_NEON_DBNAME = $uri.AbsolutePath.TrimStart('/')
}

$failed = 0
foreach ($t in $targets) {
    Write-Host "== dbt $Command --target $t (report language: $Language)" -ForegroundColor Cyan
    & $dbt @($Command -split ' ') --target $t --profiles-dir $PSScriptRoot --project-dir $PSScriptRoot --vars "report_language: $Language"
    if ($LASTEXITCODE -ne 0) { $failed++ }
}
exit $failed
