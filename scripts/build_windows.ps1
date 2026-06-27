$ErrorActionPreference = "Stop"

npm ci
npm run build
python -m pip install -e ".[dev]"
python -m pytest
python -m PyInstaller --noconfirm --clean shift_planner.spec

$output = Join-Path $PSScriptRoot "..\dist\ShiftPlanner"
if (-not (Test-Path $output)) {
    throw "Windows distribution was not generated."
}

Write-Host "Build completed: $output"
