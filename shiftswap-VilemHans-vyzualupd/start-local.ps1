$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot

$env:DJANGO_DEBUG = 'True'
if (-not $env:DJANGO_SECRET_KEY) { $env:DJANGO_SECRET_KEY = 'local-development-only' }
if ($env:DATABASE_URL) { throw 'Unset DATABASE_URL before starting the local SQLite server.' }

$venvPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$uv = Get-Command uv -ErrorAction SilentlyContinue
$ready = $false
if (Test-Path -LiteralPath $venvPython) {
    & $venvPython --version
    $ready = $LASTEXITCODE -eq 0
}

if (-not $ready) {
    if ($uv) {
        $env:UV_CACHE_DIR = Join-Path $PSScriptRoot '.uv-cache'
        $env:UV_PYTHON_INSTALL_DIR = Join-Path $PSScriptRoot '.uv-python'
        & $uv.Source venv --python 3.14 .venv
    } elseif (Get-Command python -ErrorAction SilentlyContinue) {
        python -m venv .venv
    } else {
        throw 'Install Python 3.12+ or uv, then run this script again.'
    }
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the virtual environment.' }
}

# Retry incomplete installations, but allow subsequent starts to work offline.
$marker = Join-Path $PSScriptRoot '.venv\requirements.sha256'
$hash = (Get-FileHash -LiteralPath requirements.txt -Algorithm SHA256).Hash
if (-not $ready -or -not (Test-Path -LiteralPath $marker) -or (Get-Content -LiteralPath $marker -Raw).Trim() -ne $hash) {
    if ($uv) {
        & $uv.Source pip install --python $venvPython -r requirements.txt
    } else {
        & $venvPython -m pip install --disable-pip-version-check -r requirements.txt
    }
    if ($LASTEXITCODE -ne 0) { throw 'Could not install project requirements.' }
    Set-Content -LiteralPath $marker -Value $hash -Encoding Ascii
}

& $venvPython manage.py migrate --noinput
if ($LASTEXITCODE -ne 0) { throw 'Could not migrate the local database.' }
& $venvPython manage.py runlocal 127.0.0.1:8000
exit $LASTEXITCODE
