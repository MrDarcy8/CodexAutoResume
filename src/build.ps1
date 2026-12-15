# Use a Python installation with requirements.txt installed.
$ErrorActionPreference = "Stop"
# PyInstaller computes a relative path between the spec and app.py on Windows.
$work = Join-Path (Split-Path -Path $PSScriptRoot -Parent) ("build\" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $work | Out-Null
$destination = Split-Path -Path $PSScriptRoot -Parent
Push-Location $PSScriptRoot
try {
    $icon = Join-Path $work "logo.png"
    python -c "import sys; from app import QApplication,logo; a=QApplication([]); assert logo(256).save(sys.argv[1])" $icon
    if ($LASTEXITCODE) { throw "Icon generation failed" }
    python -m PyInstaller --clean --noconfirm --windowed --onefile --noupx --log-level WARN --name CodexAutoResume --icon $icon --specpath $work --workpath $work --distpath $destination app.py
    if ($LASTEXITCODE) { throw "Packaging failed" }
    Write-Output (Join-Path $destination "CodexAutoResume.exe")
} finally {
    Pop-Location
}
