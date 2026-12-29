# Crea el entorno de Python y un acceso directo. Uso:
#   powershell -ExecutionPolicy Bypass -File instalar.ps1
param([string]$Shortcuts = [Environment]::GetFolderPath('Desktop'))
$ErrorActionPreference = 'Stop'
$here = $PSScriptRoot
$python = Join-Path $here '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) {
    $version = '3.13', '3.12' | Where-Object { & py "-$_" -c 'pass' 2>$null; $LASTEXITCODE -eq 0 } | Select-Object -First 1
    if (-not $version) { throw 'Python 3.12 or 3.13 is required: https://www.python.org/downloads/windows/' }
    & py "-$version" -m venv (Join-Path $here '.venv')
    if ($LASTEXITCODE) { throw 'Could not create the Python environment.' }
}
& $python -m pip install --quiet --disable-pip-version-check -r (Join-Path $here 'requirements.txt')
if ($LASTEXITCODE) { throw 'Could not install the Python packages.' }
$link = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $Shortcuts 'asha-bridge.lnk'))
$link.TargetPath = Join-Path $here '.venv\Scripts\pythonw.exe'
$link.Arguments = '"' + (Join-Path $here 'asha_app.py') + '"'
$link.WorkingDirectory = $here
$link.IconLocation = Join-Path $here 'audifono.ico'
$link.Save()
Write-Output "OK: $(Join-Path $Shortcuts 'asha-bridge.lnk')"
