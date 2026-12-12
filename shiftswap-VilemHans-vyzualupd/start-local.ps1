$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $projectRoot

$env:DJANGO_DEBUG = 'True'
if (-not $env:DJANGO_SECRET_KEY) { $env:DJANGO_SECRET_KEY = 'local-development-only' }

$venvPython = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (Test-Path $venvPython) {
    & $venvPython --version *> $null
    if ($LASTEXITCODE -eq 0) {
        & $venvPython manage.py runserver 127.0.0.1:8000
        exit $LASTEXITCODE
    }
    Write-Host 'The existing virtual environment is broken; rebuilding it.' -ForegroundColor Yellow
}

$uv = Get-Command uv -ErrorAction SilentlyContinue
if (-not $uv) {
    throw 'Python is unavailable and uv is not installed. Install Python 3.12+ or uv, then run this script again.'
}

$env:UV_CACHE_DIR = Join-Path $projectRoot '.uv-cache'
$env:UV_PYTHON_INSTALL_DIR = Join-Path $projectRoot '.uv-python'
& $uv.Source venv --python 3.14 .venv
if ($LASTEXITCODE -ne 0) { throw 'Could not create the virtual environment.' }
& $uv.Source pip install --python $venvPython -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw 'Could not install project requirements.' }
& $venvPython manage.py runserver 127.0.0.1:8000
exit $LASTEXITCODE
