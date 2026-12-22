[CmdletBinding()]
param(
    [string]$Python = 'python',
    [string]$Iscc,
    [string]$ExistingBuilder,
    [string]$WebViewCab,
    [ValidatePattern('^[0-9A-Fa-f]{40}$')][string]$CertificateThumbprint,
    [string]$SignTool,
    [switch]$RequireSignature,
    [switch]$PortableOnly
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

if ($RequireSignature -and !$CertificateThumbprint) { throw 'A signing certificate is required.' }
if ($CertificateThumbprint) {
    $cert = Get-Item -LiteralPath "Cert:\CurrentUser\My\$CertificateThumbprint"
    if (!$cert.HasPrivateKey -or $cert.NotAfter -le (Get-Date) -or $cert.NotBefore -gt (Get-Date) -or
        '1.3.6.1.5.5.7.3.3' -notin $cert.EnhancedKeyUsageList.ObjectId) {
        throw 'Expected an active CurrentUser code signing certificate with a private key.'
    }
    if (!$SignTool) {
        $SignTool = (Get-ChildItem "${env:ProgramFiles(x86)}\Windows Kits\10\bin\*\x64\signtool.exe" |
            Sort-Object FullName -Descending | Select-Object -First 1).FullName
    }
    $SignTool = (Get-Item -LiteralPath $SignTool).FullName
    $signArgs = @('sign', '/sha1', $CertificateThumbprint, '/fd', 'SHA256', '/tr', 'http://timestamp.digicert.com', '/td', 'SHA256')
}

function Confirm-LoomisSignature([string]$File) {
    Invoke-Checked $SignTool @('verify', '/pa', '/all', $File)
    $signature = Get-AuthenticodeSignature -LiteralPath $File
    if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Thumbprint -ne $CertificateThumbprint -or
        !$signature.TimeStamperCertificate) { throw "Untrusted, wrong or untimestamped signature on $File" }
}

if ($WebViewCab) { $WebViewCab = (Get-Item -LiteralPath $WebViewCab).FullName }

function Add-LoomisWebView {
    $package = 'Microsoft.WebView2.FixedVersionRuntime.159.0.4402.78.x64'
    $url = "https://msedge.sf.dl.delivery.mp.microsoft.com/filestreamingservice/files/bedba21e-005c-4139-81c2-3d01146d4940/$package.cab"
    $expected = 'D54077F554CD2C9091184320396A4264DC21507C21C5985B487287AB9840682A'
    $cab = $WebViewCab
    if (!$cab) {
        $cab = Join-Path $root "build\$package.cab"
        Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $cab
    }
    if ((Get-FileHash -LiteralPath $cab -Algorithm SHA256).Hash -ne $expected) { throw 'WebView2 CAB checksum mismatch.' }
    $signature = Get-AuthenticodeSignature -LiteralPath $cab
    if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch 'CN=Microsoft Corporation,') {
        throw 'WebView2 CAB does not have a valid Microsoft signature.'
    }
    $stage = New-Item -ItemType Directory -Path (Join-Path $root 'build\webview2')
    Invoke-Checked "$env:SystemRoot\System32\expand.exe" @($cab, '-F:*', $stage.FullName)
    $runtime = Join-Path $stage.FullName $package
    foreach ($file in 'msedgewebview2.exe','msedge.dll','icudtl.dat','resources.pak') {
        if (!(Test-Path -LiteralPath (Join-Path $runtime $file) -PathType Leaf)) { throw "Missing WebView2 $file" }
    }
    Move-Item -LiteralPath $runtime -Destination (Join-Path $root 'dist\Loomis\_internal\WebView2')
}

if (-not $PortableOnly) {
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
    $Iscc = (Get-Item -LiteralPath $Iscc).FullName
    if (-not (Test-Path -LiteralPath $Iscc -PathType Leaf)) {
        throw "Inno Setup compiler is not a file: $Iscc"
    }
    Write-Host "Inno Setup $((Get-Item -LiteralPath $Iscc).VersionInfo.ProductVersion)"
}

Push-Location -LiteralPath $root
try {
    Invoke-Checked $Python @('--version')
    Invoke-Checked $Python @('-c', 'import sys, platform; sys.exit(0 if platform.system() == ''Windows'' and platform.machine().lower() in (''amd64'', ''x86_64'') and sys.maxsize > 2**32 and sys.version_info[:2] == (3, 11) else ''The installer requires Windows x64 and Python 3.11.'')')
    $version = & $Python -c 'from backend.release import RELEASE; print(RELEASE)'
    if ($LASTEXITCODE -ne 0 -or -not $version) { throw 'Missing release version' }
    $archive = Join-Path $root "release\Loomis-v${version}-win64-portable.zip"
    if ((Test-Path -LiteralPath $archive) -or (Test-Path -LiteralPath "$archive.tmp")) {
        throw "The output already exists. Keep it and build in a fresh checkout: $archive"
    }
    if (Test-Path -LiteralPath 'dist/Loomis') { throw 'Use an isolated checkout without dist/Loomis.' }
    foreach ($cli in @('git', 'gh', 'rg', 'docker', 'node', 'npm', 'codex', 'claude', 'opencode', 'qwen')) {
        $command = Get-Command $cli -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($command) {
            Write-Host "$cli version"
            try {
                Invoke-Checked $command.Source @('--version')
            } catch {
                Write-Warning "Optional CLI version unavailable for ${cli}. $($_.Exception.Message)"
            }
        } else {
            Write-Warning "Optional CLI unavailable: $cli"
        }
    }
    New-Item -ItemType Directory -Force -Path build, release | Out-Null
    if ($ExistingBuilder) {
        $builder = (Get-Item -LiteralPath $ExistingBuilder -ErrorAction Stop).FullName
        $verifyBuilder = @'
from importlib.metadata import version
from pathlib import Path
import sys
from packaging.requirements import Requirement
if sys.version_info[:2] != (3, 11) or sys.maxsize <= 2**32:
    sys.exit("Expected Python 3.11 x64")
for filename in ("requirements.txt", "requirements-dev.txt"):
    for line in Path(filename).read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        spec = Requirement(line)
        if spec.marker and not spec.marker.evaluate():
            continue
        if filename.endswith("-dev.txt") and not spec.marker:
            continue
        if version(spec.name) not in spec.specifier:
            sys.exit(f"Unexpected builder dependency: {spec.name}")
'@
        $verifyBuilder | & $builder -
        if ($LASTEXITCODE -ne 0) { throw 'Existing build environment differs from the release pins.' }
    } else {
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
        Invoke-Checked $builder @('-m', 'pip', '--version')
        Invoke-Checked $builder @('-m', 'pip', '--disable-pip-version-check', 'install', '-r', 'requirements.txt', '-c', 'requirements-dev.txt', 'pyinstaller')
    }
    Invoke-Checked $builder @('-m', 'pip', 'check')
    Invoke-Checked $builder @('-m', 'pip', 'list', '--format=freeze')
    Invoke-Checked $builder @('-m', 'PyInstaller', '--version')
    Invoke-Checked $builder @('-c', 'from dulwich import porcelain')
    $prepareRelayEndpoint = @'
import json
import os
from pathlib import Path

raw_endpoint = json.loads(Path("relay_endpoint.json").read_text(encoding="utf-8-sig"))
endpoint = {key: raw_endpoint[key] for key in ("url", "fallback_urls", "updated_at", "github_client_id")
            if key in raw_endpoint}
client_id = os.environ.get("GITHUB_CLIENT_ID", "").strip()
if client_id:
    endpoint["github_client_id"] = client_id
Path("build/relay_endpoint.json").write_text(json.dumps(endpoint, indent=2) + "\n", encoding="utf-8")
'@
    $prepareRelayEndpoint | & $builder -
    if ($LASTEXITCODE -ne 0) {
        throw 'Could not prepare the public relay endpoint configuration.'
    }

    $generateAssets = @"
from pathlib import Path

from PIL import Image, ImageOps

with Image.open('desktop/ui/favicon.png') as source:
    icon = ImageOps.pad(source.convert('RGBA'), (256, 256), method=Image.Resampling.LANCZOS)
icon.save('build/loomis.ico', sizes=[(size, size) for size in (16, 32, 48, 64, 128, 256)])
icon.resize((64, 64), Image.Resampling.LANCZOS).save('desktop/ui/email-logo.png', optimize=True)

assets = Path('scripts/installer_assets')
assets.mkdir(exist_ok=True)
logo = icon.crop(icon.getbbox())
ink = ImageOps.grayscale(logo).point(lambda value: 94 + value * 161 // 255).convert('RGBA')
ink.putalpha(logo.getchannel('A'))
for name, size, limit in [('large', (164, 314), 108), ('small', (55, 55), 42)]:
    mark = ImageOps.contain(ink, (limit, limit), Image.Resampling.LANCZOS)
    canvas = Image.new('RGB', size, '#161616')
    canvas.paste(mark, ((size[0] - mark.width) // 2, (size[1] - mark.height) // 2), mark)
    canvas.save(assets / f'wizard_{name}.bmp')
"@
    $generateAssets | & $builder -
    if ($LASTEXITCODE -ne 0) {
        throw 'Could not generate the release icons.'
    }

    $appIcon = Join-Path $root 'build\loomis.ico'
    $arguments = @(
        '-m', 'PyInstaller', '--clean', '--noconfirm', '--onedir', '--windowed',
        '--optimize', '2', '--noupx', '--name', 'Loomis', '--icon', $appIcon,
        '--specpath', 'build', '--workpath', 'build/pyinstaller', '--distpath', 'dist',
        '--paths', $root,
        '--collect-data', 'emoji',
        '--collect-all', 'dulwich',
        '--collect-data', 'faster_whisper',
        '--collect-binaries', 'ctranslate2',
        '--add-data', "${root}/desktop/ui:desktop/ui",
        '--add-data', "${root}/worker/gamedev/godot_runtime:worker/gamedev/godot_runtime",
        '--add-data', "${root}/worker/gamedev/native_runtime:worker/gamedev/native_runtime",
        '--add-data', "${root}/worker/gamedev/roblox_runtime:worker/gamedev/roblox_runtime"
    )
    # Aiogram imports unittest.mock at startup, and pydoc supports runtime help.
    foreach ($module in @(
        'tkinter', '_tkinter', 'tcl', 'tk',
        'pytest', '_pytest', 'pluggy', 'iniconfig',
        'doctest', 'lib2to3', 'test',
        'matplotlib', 'scipy', 'pandas', 'IPython'
    )) {
        $arguments += @('--exclude-module', $module)
    }
    foreach ($module in @('uvicorn', 'aiosqlite', 'aiogram', 'httpx', 'socksio', 'webview', 'PIL', 'sqlalchemy.dialects.sqlite.aiosqlite')) {
        $arguments += @('--hidden-import', $module)
    }
    $arguments += 'desktop/app.py'
    Invoke-Checked $builder $arguments
    Add-LoomisWebView
    if ($CertificateThumbprint) {
        $desktopExe = Join-Path $root 'dist\Loomis\Loomis.exe'
        Invoke-Checked $SignTool ($signArgs + @($desktopExe))
        Confirm-LoomisSignature $desktopExe
    }

    Copy-Item -LiteralPath .env.example, build/relay_endpoint.json -Destination dist/Loomis -Force
    Copy-Item -LiteralPath LICENSE -Destination dist/Loomis/LICENSE -Force

    $temporaryArchive = "$archive.tmp"
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    try {
        [IO.Compression.ZipFile]::CreateFromDirectory(
            (Join-Path $root 'dist\Loomis'), $temporaryArchive,
            [IO.Compression.CompressionLevel]::Optimal, $true
        )
        Invoke-Checked $builder @('scripts/check_windows_build.py', '--portable', $temporaryArchive)
        if (-not $PortableOnly) {
            $compilerArgs = @('scripts/Loomis.iss')
            if ($CertificateThumbprint) {
                $signCommand = '/SLoomisSign=$q' + $SignTool + '$q ' + ($signArgs -join ' ') + ' $f'
                $compilerArgs = @('/DSignedBuild', $signCommand) + $compilerArgs
            }
            Invoke-Checked $Iscc $compilerArgs
            if ($CertificateThumbprint) {
                Confirm-LoomisSignature (Join-Path $root "release\Loomis-Setup-v$version.exe")
            }
        }
        Move-Item -LiteralPath $temporaryArchive -Destination $archive
        Get-FileHash -Algorithm SHA256 -LiteralPath $archive
    } finally {
        if (Test-Path -LiteralPath $temporaryArchive) {
            Remove-Item -LiteralPath $temporaryArchive -Force
        }
    }
} finally {
    Pop-Location
}
