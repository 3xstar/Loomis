[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$endpointFile = 'relay_endpoint.json'
$git = Get-Command git -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1

function Publish-Endpoint([string]$Url) {
    if ($git) {
        $status = & $git.Source status --porcelain -- $endpointFile
        if ($LASTEXITCODE -ne 0 -or $status) {
            Write-Warning "Git cannot publish $endpointFile while it has local changes or status fails."
            return
        }
        $branch = & $git.Source branch --show-current
        if ($LASTEXITCODE -ne 0 -or $branch -ne 'main') {
            Write-Warning 'Switch to main to publish the relay endpoint.'
            return
        }
    }

    $path = Join-Path $root $endpointFile
    if (Test-Path -LiteralPath $path) {
        $existing = Get-Content -LiteralPath $path -Raw | ConvertFrom-Json
        if ($existing.url -eq $Url) {
            return
        }
    }
    $document = [ordered]@{ url = $Url; updated_at = [DateTime]::UtcNow.ToString('o') }
    [IO.File]::WriteAllText($path, (($document | ConvertTo-Json) + [Environment]::NewLine))
    if (-not $git) {
        Write-Warning 'Git is unavailable. The relay endpoint was updated locally.'
        return
    }
    & $git.Source add -- $endpointFile
    if ($LASTEXITCODE -ne 0) {
        throw 'Could not stage the relay endpoint.'
    }
    & $git.Source commit --only -m 'chore(relay): update active relay endpoint' -- $endpointFile
    if ($LASTEXITCODE -ne 0) {
        throw 'Could not commit the relay endpoint.'
    }
    & $git.Source push origin main
    if ($LASTEXITCODE -ne 0) {
        throw 'Could not push the relay endpoint to origin/main.'
    }
}

$cloudflared = (Get-Command cloudflared -CommandType Application | Select-Object -First 1).Source
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    $python = (Get-Command python -CommandType Application | Select-Object -First 1).Source
}
$logs = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
New-Item -ItemType Directory -Path $logs | Out-Null
$relayOutput = Join-Path $logs 'uvicorn.out'
$relayErrors = Join-Path $logs 'uvicorn.err'
$tunnelOutput = Join-Path $logs 'cloudflared.out'
$tunnelErrors = Join-Path $logs 'cloudflared.err'
$relay = $null
$tunnel = $null
$activeUrl = $null

Push-Location -LiteralPath $root
try {
    $relay = Start-Process -FilePath $python -ArgumentList '-m uvicorn relay_server.main:app --host 0.0.0.0 --port 8787' -WorkingDirectory $root -WindowStyle Hidden -PassThru -RedirectStandardOutput $relayOutput -RedirectStandardError $relayErrors
    $tunnel = Start-Process -FilePath $cloudflared -ArgumentList 'tunnel --protocol http2 --url http://127.0.0.1:8787' -WorkingDirectory $root -WindowStyle Hidden -PassThru -RedirectStandardOutput $tunnelOutput -RedirectStandardError $tunnelErrors
    while (-not $relay.HasExited -and -not $tunnel.HasExited) {
        $match = Select-String -LiteralPath $tunnelOutput, $tunnelErrors -Pattern 'https://[a-z0-9-]+\.trycloudflare\.com\b' |
            Select-Object -Last 1
        if ($match) {
            $url = $match.Matches[0].Value
            if ($url -ne $activeUrl) {
                $activeUrl = $url
                Write-Host "Relay tunnel: $url"
                try {
                    Publish-Endpoint $url
                } catch {
                    Write-Warning $_.Exception.Message
                }
            }
        }
        Start-Sleep -Milliseconds 500
    }
    if ($relay.HasExited) {
        Get-Content -LiteralPath $relayErrors -Tail 15
        throw "Uvicorn exited with code $($relay.ExitCode)."
    }
    Get-Content -LiteralPath $tunnelErrors -Tail 15
    throw "cloudflared exited with code $($tunnel.ExitCode)."
} finally {
    foreach ($process in @($tunnel, $relay)) {
        if ($process -and -not $process.HasExited) {
            & taskkill.exe /PID $process.Id /T /F 2>$null | Out-Null
            $process.WaitForExit(3000) | Out-Null
        }
    }
    Remove-Item -LiteralPath $relayOutput, $relayErrors, $tunnelOutput, $tunnelErrors, $logs -ErrorAction SilentlyContinue
    Pop-Location
}
