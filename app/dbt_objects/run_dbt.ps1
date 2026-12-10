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
    [string]$Vault = 'kvigniteautopilot',
    [switch]$DuplicateAudit,
    [switch]$EmailOnFailure
)
$ErrorActionPreference = 'Stop'
$dbt = Join-Path $env:LOCALAPPDATA 'IgniteAutopilot\dbt-venv\Scripts\dbt.exe'
if (-not (Test-Path $dbt)) { throw "dbt is not installed at $dbt. The Windows installer creates this environment when dbt.exe is missing." }
Set-Location $PSScriptRoot
if ($EmailOnFailure -and -not $DuplicateAudit) { throw 'EmailOnFailure requires DuplicateAudit.' }

$targets = if ($Target -eq 'all') { @('erp', 'neon') } else { @($Target) }
$neonReady = $true
if ('neon' -in $targets -and -not $env:DBT_NEON_HOST) {
    $url = az keyvault secret show --vault-name $Vault --name AUTOPILOT-DATABASE-URL --query value -o tsv 2>$null
    if ($url) {
        $uri = [Uri]($url -replace '^postgres(ql)?://', 'https://')
        $user, $password = $uri.UserInfo.Split(':', 2)
        $env:DBT_NEON_HOST = $uri.Host
        $env:DBT_NEON_USER = [Uri]::UnescapeDataString($user)
        $env:DBT_NEON_PASSWORD = [Uri]::UnescapeDataString($password)
        $env:DBT_NEON_DBNAME = $uri.AbsolutePath.TrimStart('/')
    }
    elseif ($DuplicateAudit) {
        $neonReady = $false
    }
    else {
        throw "Neon URL not available: sign in with 'az login' (Key Vault $Vault)"
    }
}

$failed = 0
foreach ($t in $targets) {
    $dbtArgs = @($Command -split ' ')
    if ($DuplicateAudit) {
        $auditTarget = Join-Path 'target/duplicate-audit' "$t-$([guid]::NewGuid())"
        $dbtArgs = @('test', '--select', 'tag:duplicate_monitor', '--target-path', $auditTarget)
    }
    Write-Host "== dbt $dbtArgs --target $t (report language: $Language)" -ForegroundColor Cyan
    if ($t -eq 'neon' -and -not $neonReady) {
        Write-Warning "Neon URL not available in Key Vault $Vault."
    }
    else {
        & $dbt @dbtArgs --target $t --profiles-dir $PSScriptRoot --project-dir $PSScriptRoot --vars "report_language: $Language"
        if ($LASTEXITCODE -eq 0) { continue }
    }
    $failed++
    if ($EmailOnFailure) {
        $notifyPython = Join-Path $env:LOCALAPPDATA 'IgniteAutopilot\venv\Scripts\python.exe'
        if (-not (Test-Path -LiteralPath $notifyPython)) {
            Write-Warning "Autopilot Python is unavailable. dbt alert delivery failed for $t."
            continue
        }
        $results = Join-Path $auditTarget 'run_results.json'
        $originalPythonPath = $env:PYTHONPATH
        try {
            $env:PYTHONPATH = (Resolve-Path '..').Path
            & $notifyPython -m dbt_objects.scripts.notify_duplicate_audit $t $results
            if ($LASTEXITCODE -ne 0) { Write-Warning "dbt alert delivery failed for $t." }
        }
        finally {
            $env:PYTHONPATH = $originalPythonPath
        }
    }
}
exit $failed
