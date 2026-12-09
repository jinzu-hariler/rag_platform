$ErrorActionPreference = 'Stop'
Set-Location (Split-Path $PSScriptRoot -Parent)
$runtimeDirectory = Join-Path $env:LOCALAPPDATA 'DocFlow'
$env:SCREEN_CATALOG_DB = Join-Path $runtimeDirectory 'platform.sqlite3'
$env:RAG_DATABASE_URL = $env:SCREEN_CATALOG_DB
$env:DOCFLOW_DATABASE_URL = $env:SCREEN_CATALOG_DB
$env:RAG_SOURCE_ROOT = Join-Path $runtimeDirectory 'imports'
& '.\.venv-win\Scripts\python.exe' -m web.screen --env-file '.\.env' --host 127.0.0.1 --port 9664

