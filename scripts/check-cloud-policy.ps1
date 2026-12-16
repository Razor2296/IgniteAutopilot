# Blocks a commit push when the cloud engine policy fails.
# Same tests as the CI step "Cloud engine policy".
$ErrorActionPreference = "Stop"
$python = Join-Path $env:LOCALAPPDATA "IgniteAutopilot\venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python)) {
    $python = "python"
}
& $python -m pytest -q --tb=short `
    app/tests/unit/core/test_code_policies.py `
    app/tests/unit/server/test_cloud_runtime.py::test_cloud_connectors_and_engine_import_on_linux
exit $LASTEXITCODE
