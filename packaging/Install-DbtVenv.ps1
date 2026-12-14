<#
.SYNOPSIS
    Create the per-user dbt virtual environment when reconciliation does not already have one.

.DESCRIPTION
    Target: %LOCALAPPDATA%\IgniteAutopilot\dbt-venv, the same folder run_dbt.ps1 and the
    reconciliation MCP already use. Reuse an existing environment and repair missing dependencies.
    Python 3.11 is taken from the source launcher path, then the Autopilot app venv, then py -3.11.
#>
$ErrorActionPreference = 'Stop'

$DataRoot = Join-Path $env:LOCALAPPDATA 'IgniteAutopilot'
$Venv = Join-Path $DataRoot 'dbt-venv'
$Dbt = Join-Path $Venv 'Scripts\dbt.exe'
$Log = Join-Path $DataRoot 'logs\dbt-venv-install.log'
$Packages = @(
    'dbt-core>=1.12,<1.13',
    'dbt-sqlserver>=1.12,<1.13',
    'pyodbc>=5.1',
    'dbt-postgres>=1.11,<1.12',
    'sqlparse>=0.6,<0.7',
    'setuptools>=84.1'
)

function Write-InstallLog {
    param([string]$Message)
    $folder = Split-Path $Log -Parent
    if (-not (Test-Path $folder)) {
        New-Item -ItemType Directory -Path $folder | Out-Null
    }
    Add-Content -Path $Log -Value ('{0} {1}' -f (Get-Date -Format 's'), $Message) -Encoding utf8
}

function Find-Python311 {
    $candidates = @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python311\python.exe'),
        (Join-Path $DataRoot 'venv\Scripts\python.exe')
    )
    foreach ($candidate in $candidates) {
        if (Test-Path $candidate) {
            return @{ Kind = 'exe'; Path = $candidate }
        }
    }
    $launcher = Get-Command py -ErrorAction SilentlyContinue
    if ($launcher) {
        & py -3.11 -c "import sys; raise SystemExit(0 if sys.version_info[:2] == (3, 11) else 1)"
        if ($LASTEXITCODE -eq 0) {
            return @{ Kind = 'py'; Path = 'py' }
        }
    }
    return $null
}

try {
    if (-not $env:LOCALAPPDATA) {
        throw 'LOCALAPPDATA is not set.'
    }
    $venvPython = Join-Path $Venv 'Scripts\python.exe'
    if (-not (Test-Path $venvPython)) {
        $python = Find-Python311
        if (-not $python) {
            throw 'Python 3.11 was not found. Install it or run run_autopilot.bat once.'
        }
        Write-InstallLog "Creating $Venv with $($python.Path)"
        if ($python.Kind -eq 'py') {
            & py -3.11 -m venv $Venv
        } else {
            & $python.Path -m venv $Venv
        }
        if ($LASTEXITCODE -ne 0) {
            throw "venv creation failed ($LASTEXITCODE)"
        }
    }
    & $venvPython -m pip install 'pip>=26.2'
    if ($LASTEXITCODE -ne 0) {
        throw "pip upgrade failed ($LASTEXITCODE)"
    }
    & $venvPython -m pip install @Packages
    if ($LASTEXITCODE -ne 0) {
        throw "dbt package install failed ($LASTEXITCODE)"
    }
    if (-not (Test-Path $Dbt)) {
        throw "dbt.exe was not created at $Dbt"
    }
    & $venvPython -m pip check
    if ($LASTEXITCODE) { throw 'dbt package compatibility check failed.' }
    & $venvPython -c "import dbt.adapters.postgres, dbt.adapters.sqlserver, pyodbc, sys; sys.exit(0 if 'ODBC Driver 18 for SQL Server' in pyodbc.drivers() else 'Install Microsoft ODBC Driver 18 for SQL Server.')"
    if ($LASTEXITCODE) { throw 'Check dbt adapters and Microsoft ODBC Driver 18 for SQL Server.' }
    Write-InstallLog "dbt environment ready at $Dbt"
    exit 0
} catch {
    Write-InstallLog $_.Exception.Message
    exit 1
}
