$ErrorActionPreference = 'Stop'
Set-Location (Split-Path $PSScriptRoot -Parent)
$env:SCREEN_CATALOG_DB = '.\catalog.sqlite3'
$env:RAG_DATABASE_URL = '.\catalog.sqlite3'
$env:DOCFLOW_DATABASE_URL = '.\output\docflow-local.sqlite3'
$env:RAG_SOURCE_ROOT = '.\knowledge'
& '.\.venv-win\Scripts\python.exe' -m web.screen --root '.\knowledge' --db '.\catalog.sqlite3' --env-file '.\preview.env' --host 127.0.0.1 --port 9663

