# Сборка LoudPad.exe и установщика LoudPad-Setup-<версия>.exe
#
#   powershell -ExecutionPolicy Bypass -File packaging\build.ps1
#
# Что делает скрипт:
#   1. проверяет/ставит зависимости Python (requirements.txt, PyInstaller, Pillow);
#   1a. проверяет наличие rnnoise\rnnoise.dll (без него сборка идёт только со спектральным ШП);
#   2. скачивает ffmpeg essentials, если его ещё нет в packaging\ffmpeg;
#   3. генерирует иконку и картинки мастера установки;
#   4. собирает onedir-сборку dist\LoudPad (PyInstaller + встроенный ffmpeg);
#   5. компилирует установщик Inno Setup: dist\LoudPad-Setup-<версия>.exe.
#
# Требования: Windows 10/11 x64, Python 3.10+ x64, интернет при первой сборке.
# При смене версии обновите APP_VERSION в loudpad.py и version_info.txt.

[CmdletBinding()]
param(
    [string]$Version = "1.2.1"
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$Packaging = Split-Path -Parent $MyInvocation.MyCommand.Path
$Root = Split-Path -Parent $Packaging
$Dist = Join-Path $Root "dist"
$Work = Join-Path $Root "build\pyinstaller"
$Cache = Join-Path $Packaging "cache"
$FfmpegDir = Join-Path $Packaging "ffmpeg"
$FfmpegExe = Join-Path $FfmpegDir "ffmpeg.exe"
$FfmpegUrl = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"

function Write-Step([string]$Text) {
    Write-Host ""
    Write-Host "=== $Text ===" -ForegroundColor Cyan
}

function Invoke-Checked([string]$Exe, [string[]]$Arguments) {
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Команда завершилась с кодом ${LASTEXITCODE}: $Exe $($Arguments -join ' ')"
    }
}

Set-Location $Root
New-Item -ItemType Directory -Force -Path $Dist, $Work, $Cache, $FfmpegDir | Out-Null

# --- 1. Python и зависимости ------------------------------------------------
Write-Step "Проверка Python и зависимостей"
$python = Get-Command python.exe -ErrorAction SilentlyContinue
if (-not $python) {
    throw "Python не найден в PATH. Установите Python 3.10+ x64 (python.org) и повторите сборку."
}
& python -c "import struct; raise SystemExit(0 if struct.calcsize('P') == 8 else 1)"
if ($LASTEXITCODE -ne 0) {
    throw "Нужен 64-битный Python."
}
& python -c "import PyQt6, sounddevice, numpy, soundfile, PyInstaller, PIL"
if ($LASTEXITCODE -ne 0) {
    Write-Host "Устанавливаю зависимости..."
    Invoke-Checked "python" @(
        "-m", "pip", "install",
        "-r", (Join-Path $Root "requirements.txt"),
        "pyinstaller", "pillow"
    )
}

# --- 2. ffmpeg --------------------------------------------------------------
if (-not (Test-Path $FfmpegExe)) {
    Write-Step "Загрузка ffmpeg essentials"
    $zip = Join-Path $Cache "ffmpeg-release-essentials.zip"
    $extract = Join-Path $Cache "ffmpeg-extract"
    if (-not (Test-Path $zip)) {
        if (Get-Command curl.exe -ErrorAction SilentlyContinue) {
            Invoke-Checked "curl.exe" @("-L", "--fail", "--retry", "3", "-o", $zip, $FfmpegUrl)
        } else {
            Invoke-WebRequest -Uri $FfmpegUrl -OutFile $zip -UseBasicParsing
        }
    }
    if (Test-Path $extract) {
        Remove-Item -Recurse -Force $extract
    }
    Expand-Archive -LiteralPath $zip -DestinationPath $extract -Force
    $bin = Get-ChildItem -LiteralPath $extract -Recurse -Filter "ffmpeg.exe" | Select-Object -First 1
    if (-not $bin) {
        throw "В скачанном архиве ffmpeg не найден ffmpeg.exe."
    }
    Copy-Item -LiteralPath $bin.FullName -Destination $FfmpegExe -Force
    $pkgRoot = Split-Path -Parent $bin.Directory.FullName
    Copy-Item -LiteralPath (Join-Path $pkgRoot "LICENSE") -Destination (Join-Path $FfmpegDir "LICENSE.txt") -Force
    Copy-Item -LiteralPath (Join-Path $pkgRoot "README.txt") -Destination (Join-Path $FfmpegDir "README.txt") -Force
    Remove-Item -Recurse -Force $extract
}
& $FfmpegExe -hide_banner -version | Select-Object -First 1

# --- 3. Иконка и картинки мастера ------------------------------------------
Write-Step "Генерация иконки и картинок установщика"
Invoke-Checked "python" @((Join-Path $Packaging "make_assets.py"))

# --- 4. PyInstaller ---------------------------------------------------------
Write-Step "Сборка dist\LoudPad (PyInstaller)"
$env:LOUDPAD_UAC_ADMIN = "1"
Invoke-Checked "python" @(
    "-m", "PyInstaller", "--noconfirm", "--clean",
    "--distpath", $Dist,
    "--workpath", $Work,
    (Join-Path $Packaging "loudpad.spec")
)
$appExe = Join-Path $Dist "LoudPad\LoudPad.exe"
if (-not (Test-Path $appExe)) {
    throw "PyInstaller не создал $appExe"
}
$appSize = [math]::Round(((Get-ChildItem -LiteralPath (Split-Path -Parent $appExe) -Recurse -File | Measure-Object Length -Sum).Sum / 1MB), 1)
Write-Host "Сборка приложения готова: $appExe (папка $appSize МБ)"

# --- 5. Inno Setup ----------------------------------------------------------
Write-Step "Поиск Inno Setup (ISCC.exe)"
$isccCandidates = @()
if ($env:ISCC_PATH) { $isccCandidates += $env:ISCC_PATH }
$isccCandidates += Join-Path $Cache "InnoSetup\ISCC.exe"
if (${env:ProgramFiles(x86)}) { $isccCandidates += Join-Path ${env:ProgramFiles(x86)} "Inno Setup 6\ISCC.exe" }
if ($env:ProgramFiles) { $isccCandidates += Join-Path $env:ProgramFiles "Inno Setup 6\ISCC.exe" }
if ($env:LOCALAPPDATA) { $isccCandidates += Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe" }
$iscc = $isccCandidates | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -First 1
if (-not $iscc) {
    $cmd = Get-Command ISCC.exe -ErrorAction SilentlyContinue
    if ($cmd) { $iscc = $cmd.Source }
}
if (-not $iscc) {
    Write-Host "ISCC.exe не найден, ставлю Inno Setup 6 в packaging\cache\InnoSetup..."
    if (-not (Get-Command winget.exe -ErrorAction SilentlyContinue)) {
        throw "Не найден ISCC.exe. Установите Inno Setup 6: https://jrsoftware.org/isdl.php (или winget install JRSoftware.InnoSetup)."
    }
    $innoDir = Join-Path $Cache "InnoSetup"
    Invoke-Checked "winget.exe" @(
        "install", "--id", "JRSoftware.InnoSetup", "--exact", "--scope", "user",
        "--silent", "--accept-package-agreements", "--accept-source-agreements",
        "--disable-interactivity", "--override",
        "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CURRENTUSER /DIR=`"$innoDir`" /NOICONS"
    )
    $iscc = Join-Path $innoDir "ISCC.exe"
    if (-not (Test-Path -LiteralPath $iscc)) {
        throw "Не удалось установить Inno Setup (ISCC.exe не найден)."
    }
}

Write-Step "Сборка установщика (Inno Setup)"
Invoke-Checked $iscc @("/DAppVersion=$Version", (Join-Path $Packaging "LoudPad.iss"))

$installer = Join-Path $Dist "LoudPad-Setup-$Version.exe"
if (-not (Test-Path -LiteralPath $installer)) {
    throw "Установщик не создан: $installer"
}

# --- 6. Портативный архив ---------------------------------------------------
Write-Step "Сборка портативного архива"
$appRoot = Split-Path -Parent $appExe
$portableName = "LoudPad-$Version-portable"
$portableZip = Join-Path $Dist "$portableName.zip"
$staging = Join-Path $Cache $portableName
if (Test-Path -LiteralPath $portableZip) { Remove-Item -LiteralPath $portableZip -Force }
if (Test-Path -LiteralPath $staging) { Remove-Item -LiteralPath $staging -Recurse -Force }
New-Item -ItemType Directory -Force -Path $staging | Out-Null
Copy-Item -LiteralPath $appRoot -Destination (Join-Path $staging "LoudPad") -Recurse
Copy-Item -LiteralPath (Join-Path $Root "vbcable") -Destination (Join-Path $staging "vbcable") -Recurse
Copy-Item -LiteralPath (Join-Path $Root "README.md") -Destination (Join-Path $staging "README.md")
Copy-Item -LiteralPath (Join-Path $Root "CHANGELOG.md") -Destination (Join-Path $staging "CHANGELOG.md")
Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem
[System.IO.Compression.ZipFile]::CreateFromDirectory(
    $staging, $portableZip, [System.IO.Compression.CompressionLevel]::Optimal, $true
)
Remove-Item -LiteralPath $staging -Recurse -Force
if (-not (Test-Path -LiteralPath $portableZip)) {
    throw "Портативный архив не создан: $portableZip"
}

$size = [math]::Round((Get-Item -LiteralPath $installer).Length / 1MB, 2)
$hash = (Get-FileHash -LiteralPath $installer -Algorithm SHA256).Hash
$zipSize = [math]::Round((Get-Item -LiteralPath $portableZip).Length / 1MB, 2)
$zipHash = (Get-FileHash -LiteralPath $portableZip -Algorithm SHA256).Hash

Write-Host ""
Write-Host "Готово!" -ForegroundColor Green
Write-Host "Установщик: $installer"
Write-Host "Размер:     $size МБ"
Write-Host "SHA-256:    $hash"
Write-Host "Портатив:   $portableZip"
Write-Host "Размер:     $zipSize МБ"
Write-Host "SHA-256:    $zipHash"
