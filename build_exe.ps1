param(
    [switch]$Console,
    [switch]$QuickStart,
    [string]$FfmpegDir = ""
)
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $here
$py = Join-Path $here ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $py)) {
    python -m venv .venv
}

# ---- FFmpeg（内置到 exe）----
# 默认自动下载 gyan.dev essentials 静态版到 .cache\ffmpeg（不入库）；
# 也可通过 -FfmpegDir 指定已有 ffmpeg.exe / ffprobe.exe 所在目录。
if (-not $FfmpegDir) {
    $cache = Join-Path $here ".cache\ffmpeg"
    $ffmpeg = Join-Path $cache "ffmpeg.exe"
    $ffprobe = Join-Path $cache "ffprobe.exe"
    if (-not (Test-Path -LiteralPath $ffmpeg) -or -not (Test-Path -LiteralPath $ffprobe)) {
        New-Item -ItemType Directory -Path $cache -Force | Out-Null
        $url = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
        $zip = Join-Path $cache "ffmpeg-release-essentials.zip"
        Write-Host "Downloading FFmpeg essentials (~114 MB) ..."
        curl.exe -L --fail --retry 2 -o $zip $url
        if ($LASTEXITCODE -ne 0) { throw "FFmpeg download failed" }
        $tmp = Join-Path $cache "extract"
        if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Recurse -Force }
        Expand-Archive -LiteralPath $zip -DestinationPath $tmp -Force
        $foundF = Get-ChildItem -LiteralPath $tmp -Recurse -Filter ffmpeg.exe | Select-Object -First 1
        $foundP = Get-ChildItem -LiteralPath $tmp -Recurse -Filter ffprobe.exe | Select-Object -First 1
        if (-not $foundF -or -not $foundP) { throw "ffmpeg.exe / ffprobe.exe not found in archive" }
        Copy-Item -LiteralPath $foundF.FullName -Destination $ffmpeg -Force
        Copy-Item -LiteralPath $foundP.FullName -Destination $ffprobe -Force
        Remove-Item -LiteralPath $tmp -Recurse -Force
        Remove-Item -LiteralPath $zip -Force
    }
} else {
    $ffmpeg = Join-Path $FfmpegDir "ffmpeg.exe"
    $ffprobe = Join-Path $FfmpegDir "ffprobe.exe"
}
if (-not (Test-Path -LiteralPath $ffmpeg)) { throw "ffmpeg.exe not found: $ffmpeg" }
if (-not (Test-Path -LiteralPath $ffprobe)) { throw "ffprobe.exe not found: $ffprobe" }
Write-Host ("Bundling FFmpeg: {0}" -f $ffmpeg)

& $py -m pip install --disable-pip-version-check -q -r requirements.txt pyinstaller
$bundleFlag = if ($QuickStart) { "--onedir" } else { "--onefile" }
$pyiArgs = @(
    "-m", "PyInstaller", "--noconfirm", "--clean", $bundleFlag,
    "--name", "BiliGet",
    "--collect-all", "yt_dlp",
    "--hidden-import", "yt_dlp",
    "--hidden-import", "cli",
    "--hidden-import", "core.bili_api",
    "--hidden-import", "core.downloader",
    "--exclude-module", "tkinter",
    "--add-binary", "$ffmpeg;.",
    "--add-binary", "$ffprobe;."
)
if ($QuickStart) {
    $pyiArgs += @("--distpath", (Join-Path $here "dist\quick"))
}
if (-not $Console) {
    $pyiArgs += "--windowed"
}
$pyiArgs += "bili_gui.py"
& $py @pyiArgs
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
if ($QuickStart) {
    $quickSrc = Join-Path $here "dist\quick\BiliGet"
    $quickOut = Join-Path $here "dist\BiliGet-QuickStart"
    if (-not (Test-Path -LiteralPath $quickSrc)) { throw "QuickStart build output not found: $quickSrc" }
    if (Test-Path -LiteralPath $quickOut) { Remove-Item -LiteralPath $quickOut -Recurse -Force }
    Move-Item -LiteralPath $quickSrc -Destination $quickOut
    $zipOut = Join-Path $here "dist\BiliGet-QuickStart.zip"
    if (Test-Path -LiteralPath $zipOut) { Remove-Item -LiteralPath $zipOut -Force }
    Compress-Archive -LiteralPath $quickOut -DestinationPath $zipOut -CompressionLevel Optimal
    $quickParent = Join-Path $here "dist\quick"
    if (Test-Path -LiteralPath $quickParent) { Remove-Item -LiteralPath $quickParent -Recurse -Force }
    Write-Host "Build OK: $quickOut\BiliGet.exe"
    Write-Host "Zip OK: $zipOut"
} else {
    Write-Host "Build OK: $here\dist\BiliGet.exe (FFmpeg bundled)"
}
