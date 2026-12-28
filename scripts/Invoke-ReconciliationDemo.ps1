# Run the existing dbt-backed regression against a fresh, loopback-only cluster.
[CmdletBinding()]
param(
    [string]$Python = 'python',
    [string]$PgBin
)
$ErrorActionPreference = 'Stop'
if (!$PgBin) {
    $PgBin = & $Python -c "import importlib.util, pathlib; print(pathlib.Path(importlib.util.find_spec('pgserver').origin).parent / 'pginstall' / 'bin')"
    if ($LASTEXITCODE) { throw 'Install pgserver in the demo venv or pass -PgBin with the PostgreSQL bin directory.' }
}
foreach ($tool in 'initdb','pg_ctl','createdb') {
    if (!(Test-Path -LiteralPath "$PgBin/$tool.exe")) { throw "Missing $tool in $PgBin" }
}
$work = New-Item -ItemType Directory -Path (Join-Path ([IO.Path]::GetTempPath()) ("ignite-demo-" + [guid]::NewGuid()))
$data = Join-Path $work.FullName 'data'
$pwFile = Join-Path $work.FullName 'password'
$password = [guid]::NewGuid().ToString('N')
$oldDsn = $env:RECONCILIATION_TEST_DSN
$oldPassword = $env:PGPASSWORD
$started = $false
Push-Location (Split-Path $PSScriptRoot -Parent)
try {
    $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
    $listener.Start()
    try { $port = $listener.LocalEndpoint.Port } finally { $listener.Stop() }
    Set-Content -LiteralPath $pwFile -Encoding Ascii -Value $password
    & "$PgBin/initdb.exe" -D $data -U postgres -A scram-sha-256 "--pwfile=$pwFile" --encoding=UTF8 --locale=C
    if ($LASTEXITCODE) { throw 'Could not initialize disposable PostgreSQL.' }
    Remove-Item -LiteralPath $pwFile
    & "$PgBin/pg_ctl.exe" -D $data -l "$work/postgres.log" -o "-h 127.0.0.1 -p $port" -w start
    if ($LASTEXITCODE) { throw 'Could not start disposable PostgreSQL.' }
    $started = $true
    $env:PGPASSWORD = $password
    & "$PgBin/createdb.exe" -h 127.0.0.1 -p $port -U postgres autopilot_test
    if ($LASTEXITCODE) { throw 'Could not create the demo database.' }
    $env:PGPASSWORD = $oldPassword
    $env:RECONCILIATION_TEST_DSN = "postgresql://postgres:$password@127.0.0.1:$port/autopilot_test"
    & $Python -m pytest -v -o addopts= "--basetemp=$work/tests" 'app/tests/unit/mcp_servers/test_documents.py::test_reconcile_payments_writes_excel_report'
    if ($LASTEXITCODE) { throw 'Reconciliation check failed.' }
    $reports = @(Get-ChildItem -LiteralPath "$work/tests" -Recurse -Filter 'Reconciliation_*.xlsx' -File)
    if ($reports.Count -ne 1) { throw 'Expected one verified English report. Check for a skipped test.' }
    $output = Join-Path ([IO.Path]::GetTempPath()) "$($work.Name).xlsx"
    Copy-Item -LiteralPath $reports[0].FullName -Destination $output
    Write-Output "F001-123 matched once. No invoices pending. Workbook saved at $output"
} finally {
    $env:RECONCILIATION_TEST_DSN = $oldDsn
    $env:PGPASSWORD = $oldPassword
    Pop-Location
    if ($started) {
        & "$PgBin/pg_ctl.exe" -D $data -m fast -w stop
        if ($LASTEXITCODE) { throw "Stop failed. Inspect the demo directory at $work." }
    }
    if ((Split-Path $work.FullName -Parent) -eq [IO.Path]::GetTempPath().TrimEnd('\') -and $work.Name -match '^ignite-demo-[0-9a-f-]{36}$' -and !(Test-Path "$data/postmaster.pid")) {
        Remove-Item -LiteralPath $work.FullName -Recurse -Force
    }
}
