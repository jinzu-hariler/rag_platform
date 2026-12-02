$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$env:DOCFLOW_OUTPUT_DIR = Join-Path $PSScriptRoot 'output'
& '..\.venv\Scripts\python.exe' -m web.screen --root '.\knowledge' --db '.\catalog.sqlite3' --env-file '.\preview.env' --host 127.0.0.1 --port 9663
