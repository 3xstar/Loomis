[CmdletBinding()]
param(
    [string]$Python = 'python',
    [string]$Iscc
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path

function Invoke-Checked {
    param([string]$Executable, [string[]]$Arguments)
    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Executable exited with code $LASTEXITCODE."
    }
}

if (-not $Iscc) {
    $onPath = Get-Command ISCC.exe -CommandType Application -ErrorAction SilentlyContinue
    if ($onPath) {
        $Iscc = $onPath.Source
    } else {
        foreach ($directory in @(${env:ProgramFiles(x86)}, $env:ProgramFiles, "$env:LOCALAPPDATA\Programs")) {
            if ($directory) {
                $candidate = Join-Path $directory 'Inno Setup 6\ISCC.exe'
                if (Test-Path -LiteralPath $candidate -PathType Leaf) {
                    $Iscc = $candidate
                    break
                }
            }
        }
    }
}
if (-not $Iscc) {
    throw 'Inno Setup 6 was not found. Install it or pass -Iscc with the path to ISCC.exe.'
}
$Iscc = (Resolve-Path -LiteralPath $Iscc).Path

Push-Location -LiteralPath $root
$relaySecretFile = $null
try {
    Invoke-Checked $Python @('-c', 'import sys, platform; sys.exit(platform.system() != ''Windows'' or platform.machine().lower() not in (''amd64'', ''x86_64'') or sys.maxsize <= 2**32 or sys.version_info < (3, 11))')
    New-Item -ItemType Directory -Force -Path build, release | Out-Null
    $venv = Join-Path $root 'build\.build-venv'
    if (Test-Path -LiteralPath $venv) {
        $resolvedVenv = (Resolve-Path -LiteralPath $venv).Path
        $build = Get-Item -LiteralPath (Join-Path $root 'build')
        $venvItem = Get-Item -LiteralPath $venv
        if ($resolvedVenv -ne $venv -or (($build.Attributes -bor $venvItem.Attributes) -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Refusing to clear the build environment at $resolvedVenv."
        }
        Remove-Item -LiteralPath $resolvedVenv -Recurse -Force
    }
    Invoke-Checked $Python @('-m', 'venv', $venv)
    $builder = Join-Path $venv 'Scripts\python.exe'
    Invoke-Checked $builder @('-m', 'pip', '--disable-pip-version-check', 'install', '-r', 'requirements.txt', 'pyinstaller')
    $relaySecretFile = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString() + '\loomis_relay_secret')
    New-Item -ItemType Directory -Path (Split-Path -Parent $relaySecretFile) | Out-Null
    $prepareRelaySecret = @'
import os
import sys
from pathlib import Path

from dotenv import dotenv_values

secret = (os.environ.get("RELAY_SECRET") or dotenv_values(".env", encoding="utf-8-sig").get("RELAY_SECRET") or "").strip()
if not secret:
    sys.exit("Set RELAY_SECRET in .env before building.")
Path(sys.argv[1]).write_text(secret, encoding="utf-8")
'@
    $prepareRelaySecret | & $builder - $relaySecretFile
    if ($LASTEXITCODE -ne 0) {
        throw 'Could not prepare the packaged relay credential.'
    }

    $generateAssets = @"
from PIL import Image, ImageOps

with Image.open('desktop/ui/favicon.png') as source:
    icon = ImageOps.pad(source.convert('RGBA'), (256, 256), method=Image.Resampling.LANCZOS)
icon.save('build/loomis.ico', sizes=[(size, size) for size in (16, 32, 48, 64, 128, 256)])
icon.resize((64, 64), Image.Resampling.LANCZOS).save('desktop/ui/email-logo.png', optimize=True)
"@
    $generateAssets | & $builder -
    if ($LASTEXITCODE -ne 0) {
        throw 'Could not generate the release icons.'
    }

    $appIcon = Join-Path $root 'build\loomis.ico'
    $windowIcon = Join-Path $root 'build\logo.ico'
    $arguments = @(
        '-m', 'PyInstaller', '--clean', '--noconfirm', '--onedir', '--windowed',
        '--optimize', '2', '--noupx', '--name', 'Loomis', '--icon', $appIcon,
        '--specpath', 'build', '--workpath', 'build/pyinstaller', '--distpath', 'dist',
        '--paths', $root,
        '--collect-data', 'emoji',
        '--add-data', "${relaySecretFile}:.",
        '--add-data', "${windowIcon}:desktop/ui"
    )
    # Use the generated icon under the filename expected by the Desktop window.
    Copy-Item -LiteralPath $appIcon -Destination $windowIcon -Force
    # Aiogram imports unittest.mock.sentinel when the backend starts.
    foreach ($module in @('tkinter', 'matplotlib', 'numpy', 'scipy', 'pandas', 'IPython', 'pytest', 'faster_whisper')) {
        $arguments += @('--exclude-module', $module)
    }
    foreach ($module in @('uvicorn', 'aiosqlite', 'aiogram', 'httpx', 'pywebview', 'webview', 'PIL', 'sqlalchemy.dialects.sqlite.aiosqlite')) {
        $arguments += @('--hidden-import', $module)
    }
    foreach ($file in @('app.js', 'email-logo.png', 'favicon.png', 'i18n.js', 'index.html', 'lighter3d.js', 'logo-dark.png', 'logo-light.png', 'styles.css')) {
        $arguments += @('--add-data', "${root}/desktop/ui/${file}:desktop/ui")
    }
    $arguments += @('--add-data', "${root}/desktop/ui/vendor/three.module.min.js:desktop/ui/vendor")
    $arguments += @('--add-data', "${root}/desktop/ui/vendor/three.LICENSE.txt:desktop/ui/vendor")
    $arguments += 'desktop/app.py'
    Invoke-Checked $builder $arguments

    Copy-Item -LiteralPath .env.example, relay_endpoint.json -Destination dist/Loomis -Force
    Copy-Item -LiteralPath LICENSE -Destination dist/Loomis/LICENSE -Force
    Invoke-Checked $Iscc @('scripts/Loomis.iss')

    $versionLine = Select-String -LiteralPath 'scripts/Loomis.iss' -Pattern '^#define LoomisVersion "([0-9]+\.[0-9]+\.[0-9]+)"$'
    $version = $versionLine.Matches[0].Groups[1].Value
    $archive = Join-Path $root "release\Loomis-v${version}-win64-portable.zip"
    $temporaryArchive = "$archive.tmp"
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    try {
        if (Test-Path -LiteralPath $temporaryArchive) {
            Remove-Item -LiteralPath $temporaryArchive -Force
        }
        [IO.Compression.ZipFile]::CreateFromDirectory(
            (Join-Path $root 'dist\Loomis'), $temporaryArchive,
            [IO.Compression.CompressionLevel]::Optimal, $true
        )
        Move-Item -LiteralPath $temporaryArchive -Destination $archive -Force
    } finally {
        if (Test-Path -LiteralPath $temporaryArchive) {
            Remove-Item -LiteralPath $temporaryArchive -Force
        }
    }
} finally {
    if ($relaySecretFile) {
        Remove-Item -LiteralPath $relaySecretFile, (Split-Path -Parent $relaySecretFile) -ErrorAction SilentlyContinue
    }
    Pop-Location
}
