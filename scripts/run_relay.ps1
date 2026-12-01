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
    $fallbacks = @()
    if (Test-Path -LiteralPath $path) {
        $existing = Get-Content -LiteralPath $path -Raw | ConvertFrom-Json
        if ($existing.PSObject.Properties['fallback_urls']) {
            $fallbacks = @($existing.fallback_urls | Where-Object { $_ -and $_ -ne $Url })
        }
        if ($existing.url -eq $Url) {
            if ($git) {
                # Publish an endpoint already committed locally, including after a failed push.
                $pending = & $git.Source log -1 --format=%H origin/main..HEAD -- $endpointFile
                if ($LASTEXITCODE -ne 0) {
                    throw 'Could not compare the local endpoint with origin/main.'
                }
                if ($pending) {
                    & $git.Source push origin main
                    if ($LASTEXITCODE -ne 0) {
                        throw 'Could not push the relay endpoint to origin/main.'
                    }
                }
            }
            return
        }
    }
    $document = [ordered]@{ url = $Url; fallback_urls = $fallbacks; updated_at = [DateTime]::UtcNow.ToString('o') }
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

$ngrok = (Get-Command ngrok -CommandType Application | Select-Object -First 1).Source
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    $python = (Get-Command python -CommandType Application | Select-Object -First 1).Source
}
$domain = & $python -c 'import sys; from dotenv import dotenv_values; print((dotenv_values(sys.argv[1]).get(''NGROK_DOMAIN'') or '''').strip())' (Join-Path $root '.env')
if ($LASTEXITCODE -ne 0) {
    throw 'Could not read NGROK_DOMAIN from .env.'
}
if (-not $domain) {
    $domain = 'paddling-tilt-dexterity.ngrok-free.dev'
}
$domain = $domain.ToLowerInvariant()
if ($domain -notmatch '^[a-z0-9-]+\.(ngrok-free\.(dev|app)|ngrok\.(app|dev|io))$') {
    throw 'NGROK_DOMAIN must be an ngrok hostname.'
}
$url = "https://$domain"
$logs = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
New-Item -ItemType Directory -Path $logs | Out-Null
$relayOutput = Join-Path $logs 'uvicorn.out'
$relayErrors = Join-Path $logs 'uvicorn.err'
$tunnelOutput = Join-Path $logs 'ngrok.out'
$tunnelErrors = Join-Path $logs 'ngrok.err'
$relay = $null
$tunnel = $null
$published = $false

Push-Location -LiteralPath $root
try {
    $relay = Start-Process -FilePath $python -ArgumentList '-m uvicorn relay_server.main:app --host 0.0.0.0 --port 8787' -WorkingDirectory $root -WindowStyle Hidden -PassThru -RedirectStandardOutput $relayOutput -RedirectStandardError $relayErrors
    $tunnel = Start-Process -FilePath $ngrok -ArgumentList "http --url=$domain 8787 --log=stdout --log-format=json" -WorkingDirectory $root -WindowStyle Hidden -PassThru -RedirectStandardOutput $tunnelOutput -RedirectStandardError $tunnelErrors
    while (-not $relay.HasExited -and -not $tunnel.HasExited) {
        if (-not $published -and
            (Select-String -LiteralPath $tunnelOutput, $tunnelErrors -SimpleMatch '"started tunnel"' -Quiet)) {
            $published = $true
            Write-Host "Relay tunnel: $url"
            try {
                Publish-Endpoint $url
            } catch {
                Write-Warning $_.Exception.Message
            }
        }
        Start-Sleep -Milliseconds 500
    }
    if ($relay.HasExited) {
        Get-Content -LiteralPath $relayErrors -Tail 15
        throw "Uvicorn exited with code $($relay.ExitCode)."
    }
    Get-Content -LiteralPath $tunnelOutput -Tail 15
    Get-Content -LiteralPath $tunnelErrors -Tail 15
    throw "ngrok exited with code $($tunnel.ExitCode)."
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
