param(
    [switch]$Console
)
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $here
$py = Join-Path $here ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $py)) {
    python -m venv .venv
}
& $py -m pip install --disable-pip-version-check -q -r requirements.txt pyinstaller
$pyiArgs = @(
    "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile",
    "--name", "BiliGet",
    "--collect-all", "yt_dlp",
    "--hidden-import", "yt_dlp",
    "--exclude-module", "tkinter",
    "bili_gui.py"
)
if (-not $Console) {
    $pyiArgs = $pyiArgs[0..4] + @("--windowed") + $pyiArgs[5..($pyiArgs.Count - 1)]
}
& $py @pyiArgs
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
Write-Host "Build OK: $here\dist\BiliGet.exe"
