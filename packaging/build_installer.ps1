<#
.SYNOPSIS
    Build Ignite Autopilot for Windows: PyInstaller onedir app + Inno Setup installer.

.DESCRIPTION
    Builds outside OneDrive (in %TEMP%) like Ignite Chat, then compiles release\IgniteAutopilot_Setup.exe.
    One executable, "Ignite Autopilot.exe", is the window (no flag), the engine (--engine) and every MCP
    server (--run-module <module>). The version comes from ENGINE_VERSION in app\server\main.py.

.EXAMPLE
    .\packaging\build_installer.ps1
    .\packaging\build_installer.ps1 -SkipInstaller     # only the PyInstaller folder (quick local test)
#>
[CmdletBinding()]
param(
    [string]$Python,
    [string]$Iscc,
    [switch]$SkipInstaller,
    [switch]$Isolated
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path $PSScriptRoot -Parent
$app = Join-Path $repo 'app'
$work = Join-Path $env:TEMP 'IgniteAutopilotBuild'
$name = 'Ignite Autopilot'

if (-not $Python) {
    $venv = Join-Path $env:LOCALAPPDATA 'IgniteAutopilot\venv\Scripts\python.exe'
    $Python = if (Test-Path $venv) { $venv } else { 'python' }
}
$version = (Select-String -Path (Join-Path $app 'server\main.py') -Pattern '^ENGINE_VERSION = "([^"]+)"').Matches[0].Groups[1].Value
Write-Host "Ignite Autopilot $version — building with $Python" -ForegroundColor Cyan

$output = Join-Path $repo 'release'
if ($Isolated) {
    $work = Join-Path $env:TEMP ("IgniteAutopilotBuild-" + [guid]::NewGuid())
    $output = Join-Path $output 'MCP'
    New-Item -ItemType Directory -Path $output -Force | Out-Null
} else {
    Get-Process -Name $name -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    if (Test-Path $work) { Remove-Item $work -Recurse -Force }
}

Write-Host '[1/2] PyInstaller (onedir, windowless)' -ForegroundColor Cyan
$pyiArgs = @(
    '-m', 'PyInstaller', '--onedir', '--noconsole', '--noconfirm', '--clean',
    '--name', $name, '--icon', (Join-Path $app 'desktop\icon.ico'),
    '--paths', $app,
    '--add-data', "$(Join-Path $app 'config');config",
    '--add-data', "$(Join-Path $app 'frontend');frontend",
    '--add-data', "$(Join-Path $app 'dbt_objects\dbt_project.yml');dbt_objects",
    '--add-data', "$(Join-Path $app 'dbt_objects\profiles.yml');dbt_objects",
    '--add-data', "$(Join-Path $app 'dbt_objects\macros');dbt_objects\macros",
    '--add-data', "$(Join-Path $app 'dbt_objects\models');dbt_objects\models",
    '--add-data', "$(Join-Path $app 'dbt_objects\seeds');dbt_objects\seeds",
    '--add-data', "$(Join-Path $app 'dbt_objects\sql\conciliacion_pagos');dbt_objects\sql\conciliacion_pagos",
    '--add-data', "$(Join-Path $app 'dbt_objects\sql\comunes');dbt_objects\sql\comunes",
    '--add-data', "$(Join-Path $app 'desktop\icon.ico');.",
    '--collect-submodules', 'backend', '--collect-submodules', 'server', '--collect-submodules', 'mcp_servers',
    '--hidden-import', 'desktop.launcher', '--hidden-import', 'win32timezone',
    # mcp is followed through the servers' imports (collect-all would pull its CLI, which needs typer);
    # webview and pythonnet ship PyInstaller hooks.
    '--collect-submodules', 'uvicorn',
    '--collect-data', 'docx', '--collect-data', 'pptx', '--collect-all', 'psycopg_binary',
    '--distpath', (Join-Path $work 'dist'), '--workpath', (Join-Path $work 'build'), '--specpath', $work,
    (Join-Path $app 'desktop\autopilot.py')
)
# --collect-submodules imports packages in a child process that ignores --paths: without PYTHONPATH it
# silently collects nothing and server/mcp_servers (started by name, never imported) would be missing.
$previousPath = $env:PYTHONPATH
$env:PYTHONPATH = $app
try {
    & $Python @pyiArgs
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed ($LASTEXITCODE)" }
} finally {
    $env:PYTHONPATH = $previousPath
}
$dist = Join-Path $work "dist\$name"
$toc = Get-Content (Join-Path $work "build\$name\PYZ-00.toc") -Raw
foreach ($module in 'server.main', 'mcp_servers.core.workspace_server', 'mcp_servers.business.documents_server', 'mcp_servers.business.ignite_search', 'mcp_servers.business.conciliacion_pagos.tools', 'mcp_servers.shared.ide_client', 'desktop.launcher') {
    if ($toc -notmatch [regex]::Escape("'$module'")) { throw "Build is missing $module" }
}
Write-Host "   app folder: $dist"

if ($SkipInstaller) { return }

Write-Host '[2/2] Inno Setup' -ForegroundColor Cyan
if (-not $Iscc) {
    $Iscc = @(
        "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe", "$env:ProgramFiles\Inno Setup 6\ISCC.exe",
        "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
    ) | Where-Object { Test-Path $_ } | Select-Object -First 1
}
if (-not $Iscc) { throw 'Inno Setup 6 (ISCC.exe) not found. Install it: choco install innosetup / winget install JRSoftware.InnoSetup' }
& $Iscc "/DSourceDir=$dist" "/DAppVersion=$version" "/O$output" (Join-Path $PSScriptRoot 'IgniteAutopilot.iss')
if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed ($LASTEXITCODE)" }
Write-Host "Listo: $(Join-Path $output 'IgniteAutopilot_Setup.exe')" -ForegroundColor Green
