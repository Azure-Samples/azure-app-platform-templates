#!/usr/bin/env pwsh
<#
.SYNOPSIS
    Starts the full local "live" deal-finder stack with concurrent web startup:
    the Next.js web app installs/starts alongside Azurite, the 4 Hosted Skills
    (MCP tool servers), and the deal-finder agent.

.DESCRIPTION
    Each Hosted Skill is a normal uv project with its own pyproject.toml.
    Startup follows the README pattern: run `uv run func start` from inside
    each skill folder and let uv create/sync `.venv` automatically. The script
    respects configured Python and npm package registries and creates each
    missing local.settings.json from its example, filling in the AI Gateway
    endpoint/key from src/agent/.env.

    The web app runs concurrently with backend startup because its API routes
    already handle an unreachable agent cleanly while skills and the agent
    come online.

.PARAMETER SkipSkills
    Don't start the 4 Hosted Skills (e.g. you already have them running, or
    you're using a real Foundry Toolbox via TOOLBOX_ENDPOINT).

.PARAMETER SkipAgent
    Don't start the deal-finder agent.

.PARAMETER SkipWeb
    Don't start the Next.js web app.

.PARAMETER KeepExisting
    Reuse live processes already recorded for this workspace. Untracked
    listeners are never reused or stopped.

.EXAMPLE
    .\scripts\dev-start.ps1
    Starts everything: 4 skills, agent, web app.

.EXAMPLE
    .\scripts\dev-start.ps1 -SkipSkills
    Starts just the agent + web app (e.g. tools already up, or using a real
    Foundry Toolbox).
#>
[CmdletBinding()]
param(
    [switch]$SkipSkills,
    [switch]$SkipAgent,
    [switch]$SkipWeb,
    [switch]$KeepExisting,
    [switch]$Clean
)

$ErrorActionPreference = 'Stop'
$ForceClean = $Clean.IsPresent -or ($env:FORCE_CLEAN -eq '1')

$DealerScriptRoot = if ($env:DEALER_SCRIPT_DIR) { $env:DEALER_SCRIPT_DIR } else { $PSScriptRoot }
$RepoRoot = if ($env:DEALER_REPO_ROOT) { $env:DEALER_REPO_ROOT } else { Split-Path -Parent $DealerScriptRoot }
$RunDir = Join-Path $RepoRoot '.dev-run'
$LogDir = Join-Path $RunDir 'logs'
$StateFile = Join-Path $RunDir 'processes.json'

$portLoader = Join-Path $DealerScriptRoot 'load-ports.ps1'
if (-not (Test-Path $portLoader)) {
    $portLoader = Join-Path $RepoRoot '../shared/load-ports.ps1'
}
if (-not (Test-Path $portLoader)) {
    throw 'Port loader not found. Expected scripts\load-ports.ps1 or the Azure App Platform shared loader.'
}
. $portLoader
Import-AppPorts $RepoRoot

function Resolve-Port {
    param([string]$Name, [int]$Default)
    $raw = [Environment]::GetEnvironmentVariable($Name, 'Process')
    if ([string]::IsNullOrEmpty($raw)) {
        return $Default
    }
    $port = 0
    if (-not [int]::TryParse($raw, [ref]$port) -or $port -lt 1024 -or $port -gt 65535) {
        throw "$Name must be an integer from 1024 to 65535."
    }
    return $port
}

$WebPort = Resolve-Port 'WEB_PORT' 3000
$AgentPort = Resolve-Port 'AGENT_PORT' 8088
$InventorySearchPort = Resolve-Port 'INVENTORY_SEARCH_PORT' 7071
$TradeInValuePort = Resolve-Port 'TRADE_IN_VALUE_PORT' 7072
$RateSheetPort = Resolve-Port 'RATE_SHEET_PORT' 7073
$DealDocPort = Resolve-Port 'DEAL_DOC_PORT' 7074
$AzuriteBlobPort = Resolve-Port 'AZURITE_BLOB_PORT' 10000
$AzuriteQueuePort = Resolve-Port 'AZURITE_QUEUE_PORT' 10001
$AzuriteTablePort = Resolve-Port 'AZURITE_TABLE_PORT' 10002

$selectedPorts = @(
    $WebPort, $AgentPort, $InventorySearchPort, $TradeInValuePort,
    $RateSheetPort, $DealDocPort, $AzuriteBlobPort, $AzuriteQueuePort,
    $AzuriteTablePort
)
if (($selectedPorts | Sort-Object -Unique).Count -ne $selectedPorts.Count) {
    throw 'Dealer ports must be unique.'
}
@{
    WEB_PORT = $WebPort
    AGENT_PORT = $AgentPort
    INVENTORY_SEARCH_PORT = $InventorySearchPort
    TRADE_IN_VALUE_PORT = $TradeInValuePort
    RATE_SHEET_PORT = $RateSheetPort
    DEAL_DOC_PORT = $DealDocPort
    AZURITE_BLOB_PORT = $AzuriteBlobPort
    AZURITE_QUEUE_PORT = $AzuriteQueuePort
    AZURITE_TABLE_PORT = $AzuriteTablePort
}.GetEnumerator() | ForEach-Object {
    [Environment]::SetEnvironmentVariable($_.Key, "$($_.Value)", 'Process')
}

New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

if ((-not $SkipSkills -or -not $SkipAgent) -and -not (Get-Command uv -ErrorAction SilentlyContinue)) {
    throw 'uv was not found on PATH. Install uv, then rerun this script.'
}

if (-not $KeepExisting) {
    Write-Host "[setup] stopping this workspace's tracked processes so startup order is deterministic..." -ForegroundColor DarkCyan
    $global:LASTEXITCODE = 0
    & (Join-Path $DealerScriptRoot 'dev-stop.ps1')
    if ($LASTEXITCODE -ne 0) { throw 'The previous app processes could not be stopped safely.' }
    # taskkill is asynchronous with respect to child handle cleanup. Give
    # Node/Functions workers a moment to release ports and log handles before
    # recreating the stack.
    Start-Sleep -Milliseconds 300
}

# Skills to start, in the order they're listed.
$Skills = [ordered]@{
    'inventory-search' = $InventorySearchPort
    'trade-in-value'   = $TradeInValuePort
    'rate-sheet'       = $RateSheetPort
    'deal-doc'         = $DealDocPort
}

Remove-Item Env:UV_FROZEN, Env:UV_LOCKED, Env:UV_NO_SYNC, Env:UV_OFFLINE -ErrorAction SilentlyContinue
$indexUrl = if ($env:PIP_INDEX_URL) { $env:PIP_INDEX_URL } elseif ($env:UV_INDEX_URL) { $env:UV_INDEX_URL } else { $env:UV_DEFAULT_INDEX }
if (-not $indexUrl -and (Get-Command python -ErrorAction SilentlyContinue)) {
    $configuredIndex = & python -m pip config get global.index-url 2>$null
    if ($LASTEXITCODE -eq 0) { $indexUrl = $configuredIndex }
}
if ($indexUrl) {
    Remove-Item Env:PIP_EXTRA_INDEX_URL, Env:UV_EXTRA_INDEX_URL -ErrorAction SilentlyContinue
    $env:PIP_INDEX_URL = $env:UV_INDEX_URL = $env:UV_DEFAULT_INDEX = $indexUrl
}

$npmRegistry = if ($env:npm_config_registry) { $env:npm_config_registry } elseif ($env:NPM_CONFIG_REGISTRY) { $env:NPM_CONFIG_REGISTRY } else { $env:MICROSOFT_CORPORATE_NPM_REGISTRY }
if ($npmRegistry) {
    $env:npm_config_registry = $npmRegistry
}

# Existing state (if any) from a prior run this script didn't clean up.
$existing = @()
if (Test-Path $StateFile) {
    try {
        $existing = @(Get-Content $StateFile -Raw | ConvertFrom-Json)
    } catch { throw "Could not read the process registry. No process was signaled; repair or remove $StateFile manually." }
}

$processes = New-Object System.Collections.Generic.List[object]
$script:stackStopped = $false
$script:webState = 'skipped'
$script:webInstallProc = $null
$script:webStopwatch = $null
$script:webInstallStopwatch = $null
$script:webPortDeadline = $null
$script:webNextHeartbeat = $null
$script:npmCommand = $null
$webDir = Join-Path $RepoRoot 'src/web'

function Format-Elapsed {
    param([System.Diagnostics.Stopwatch]$Stopwatch)
    return $Stopwatch.Elapsed.TotalSeconds.ToString('0.0', [System.Globalization.CultureInfo]::InvariantCulture) + 's'
}

function Write-Phase {
    param([string]$Message)
    Write-Host "[phase] $Message" -ForegroundColor Cyan
}

function Test-PortListening {
    param([int]$Port)
    if (Get-Command Get-NetTCPConnection -ErrorAction SilentlyContinue) {
        $conns = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
        return [bool]$conns
    }
    $client = [System.Net.Sockets.TcpClient]::new()
    try {
        return ($client.ConnectAsync('127.0.0.1', $Port).Wait(150) -and $client.Connected)
    } catch {
        return $false
    } finally {
        $client.Dispose()
    }
}

function Test-TrackedProcess {
    param([object]$Entry)
    if (-not $Entry -or -not $Entry.pid) {
        return $false
    }
    $process = Get-Process -Id $Entry.pid -ErrorAction SilentlyContinue
    if (-not $process) {
        return $false
    }
    if (-not $Entry.startedAt) { throw "PID $($Entry.pid) has no recorded start identity. Verify it manually before continuing." }
    $actual = $process.StartTime.ToUniversalTime()
    if ($actual -ne ([datetime]$Entry.startedAt).ToUniversalTime()) { return $false }
    return $true
}

function Save-ProcessState {
    $tmpState = Join-Path $RunDir "processes.tmp.$PID.json"
    $json = if ($processes.Count -eq 0) {
        '[]'
    } elseif ($processes.Count -eq 1) {
        "[$($processes[0] | ConvertTo-Json -Depth 4)]"
    } else {
        $processes | ConvertTo-Json -Depth 4
    }
    [System.IO.File]::WriteAllText($tmpState, $json, [System.Text.UTF8Encoding]::new($false))
    Move-Item -Force -LiteralPath $tmpState -Destination $StateFile
}

function Stop-WebInstall {
    if ($script:webInstallProc) {
        try {
            if (-not $script:webInstallProc.HasExited) {
                if ($env:OS -eq 'Windows_NT') {
                    & taskkill.exe /PID $script:webInstallProc.Id /T /F 2>$null | Out-Null
                } else {
                    Stop-Process -Id $script:webInstallProc.Id -Force -ErrorAction SilentlyContinue
                }
                $null = $script:webInstallProc.WaitForExit(3000)
            }
        } catch { }
        $script:webInstallProc = $null
    }
}

function Restore-SkillRequirements {
    foreach ($skillName in $Skills.Keys) {
        $sDir = Join-Path $RepoRoot "src/skills/$skillName"
        $rPath = Join-Path $sDir 'requirements.txt'
        $rStash = Join-Path $sDir '.requirements.azd.bak'
        if ((Test-Path -LiteralPath $rStash) -and -not (Test-Path -LiteralPath $rPath)) {
            Move-Item -Force -LiteralPath $rStash -Destination $rPath
        }
    }
}

function Stop-PartialStack {
    if ($script:stackStopped) { return }
    $script:stackStopped = $true
    Stop-WebInstall
    Restore-SkillRequirements
    Save-ProcessState
    & (Join-Path $DealerScriptRoot 'dev-stop.ps1')
}

if ($KeepExisting) {
    foreach ($entry in $existing) {
        if (Test-TrackedProcess -Entry $entry) {
            $processes.Add($entry)
        }
    }
    Save-ProcessState
}

function Wait-PortListening {
    param(
        [string]$Name,
        [int]$Port,
        [int]$TimeoutSeconds = 120,
        [string]$PhaseLabel = $Name
    )

    $stopwatch = [System.Diagnostics.Stopwatch]::StartNew()
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    $nextHeartbeat = (Get-Date).AddSeconds(15)
    while ($true) {
        if (Test-PortListening -Port $Port) {
            Write-Host ("[{0}] READY on port {1}" -f $Name, $Port) -ForegroundColor Green
            return $true
        }
        $entry = $processes | Where-Object name -EQ $Name | Select-Object -First 1
        if ($entry -and $entry.pid -and -not (Get-Process -Id $entry.pid -ErrorAction SilentlyContinue)) {
            Write-Host ("[{0}] process exited before opening port {1}" -f $Name, $Port) -ForegroundColor Red
            foreach ($logPath in @($entry.log, $entry.errlog)) {
                if ($logPath -and (Test-Path $logPath)) {
                    Write-Host "--- tail: $logPath ---" -ForegroundColor Red
                    Get-Content $logPath -Tail 40 | Write-Host
                }
            }
            return $false
        }
        if ($Name -ne 'web') {
            Advance-WebStartup
            if (Test-PortListening -Port $Port) {
                Write-Host ("[{0}] READY on port {1}" -f $Name, $Port) -ForegroundColor Green
                return $true
            }
        }
        if ((Get-Date) -ge $deadline) {
            break
        }
        if ((Get-Date) -ge $nextHeartbeat) {
            Write-Phase ("{0}: waiting on port {1} ({2})..." -f $PhaseLabel, $Port, (Format-Elapsed $stopwatch))
            $nextHeartbeat = (Get-Date).AddSeconds(15)
        }
        Start-Sleep -Milliseconds 150
    }

    Write-Host ("[{0}] FAILED to listen on port {1} within {2}s" -f $Name, $Port, $TimeoutSeconds) -ForegroundColor Red
    $entry = $processes | Where-Object name -EQ $Name | Select-Object -First 1
    if ($entry) {
        foreach ($logPath in @($entry.log, $entry.errlog)) {
            if ($logPath -and (Test-Path $logPath)) {
                Write-Host "--- tail: $logPath ---" -ForegroundColor Red
                Get-Content $logPath -Tail 40 | Write-Host
            }
        }
    }
    return $false
}

function Wait-WebHttpReady {
    $deadline = (Get-Date).AddSeconds(45)
    while ((Get-Date) -lt $deadline) {
        $entry = $processes | Where-Object name -EQ 'web' | Select-Object -First 1
        if (-not $entry -or -not (Test-TrackedProcess -Entry $entry)) {
            Write-Warning '[web] process exited before HTTP readiness'
            return $false
        }
        $remaining = [Math]::Max(1, [Math]::Ceiling(($deadline - (Get-Date)).TotalSeconds))
        $requestTimeout = [Math]::Min(5, $remaining)
        try {
            $response = Invoke-WebRequest -Uri "http://127.0.0.1:$WebPort/" `
                -UseBasicParsing -TimeoutSec $requestTimeout -MaximumRedirection 0 -ErrorAction Stop
            if ([int]$response.StatusCode -lt 500) {
                Write-Host "[web] HTTP READY on port $WebPort" -ForegroundColor Green
                return $true
            }
        } catch {
            $status = $_.Exception.Response.StatusCode
            if ($status -and [int]$status -ge 100 -and [int]$status -lt 500) {
                Write-Host "[web] HTTP READY on port $WebPort" -ForegroundColor Green
                return $true
            }
        }
        Start-Sleep -Milliseconds 150
    }
    Write-Warning '[web] FAILED HTTP readiness within 45s'
    return $false
}

function Start-Tracked {
    param(
        [string]$Name,
        [string]$WorkingDirectory,
        [string]$FilePath,
        [string[]]$ArgumentList,
        [int]$Port
    )

    if (Test-PortListening -Port $Port) {
        $owned = $processes |
            Where-Object { $_.name -eq $Name -and $_.port -eq $Port -and (Test-TrackedProcess -Entry $_) } |
            Select-Object -First 1
        if ($owned) {
            Write-Host ("[{0}] already running for this workspace on port {1}" -f $Name, $Port) -ForegroundColor Yellow
            return $owned
        }
        $message = "[$Name] cannot start: port $Port is owned by an untracked process. Reallocate this app's ports and retry."
        Stop-PartialStack
        throw $message
    }

    $stdout = Join-Path $LogDir "$Name.out.log"
    $stderrLog = Join-Path $LogDir "$Name.err.log"

    Write-Host ("[{0}] starting in {1} -> port {2} (log: {3})" -f $Name, $WorkingDirectory, $Port, $stdout) -ForegroundColor Cyan

    $startParams = @{
        FilePath               = $FilePath
        ArgumentList           = $ArgumentList
        WorkingDirectory       = $WorkingDirectory
        RedirectStandardOutput = $stdout
        RedirectStandardError  = $stderrLog
        PassThru               = $true
    }
    if ($env:OS -eq 'Windows_NT') {
        $startParams['WindowStyle'] = 'Hidden'
    }
    $proc = Start-Process @startParams

    $processes.Add([pscustomobject]@{
        name        = $Name
        port        = $Port
        pid         = $proc.Id
        log         = $stdout
        errlog      = $stderrLog
        started     = $true
        preexisting = $false
        startedAt   = $proc.StartTime.ToUniversalTime().ToString('O')
    })
    Save-ProcessState
    return $processes[$processes.Count - 1]
}

function Add-TrackedAlias {
    param(
        [string]$Name,
        [int]$Port,
        [object]$Source
    )
    if (-not ($processes | Where-Object { $_.name -eq $Name -and $_.port -eq $Port })) {
        $processes.Add([pscustomobject]@{
            name        = $Name
            port        = $Port
            pid         = $Source.pid
            log         = $Source.log
            errlog      = $Source.errlog
            started     = $Source.started
            preexisting = $Source.preexisting
            startedAt   = $Source.startedAt
        })
        Save-ProcessState
    }
}

function Start-WebDevServer {
    $previousAgentUrl = [Environment]::GetEnvironmentVariable('AGENT_URL', 'Process')
    [Environment]::SetEnvironmentVariable('AGENT_URL', "http://127.0.0.1:$AgentPort", 'Process')
    try {
        $null = Start-Tracked -Name 'web' -WorkingDirectory $webDir -FilePath $script:npmCommand.Source `
            -ArgumentList @('run', 'dev', '--', '--port', "$WebPort") -Port $WebPort
    } finally {
        [Environment]::SetEnvironmentVariable('AGENT_URL', $previousAgentUrl, 'Process')
    }
    $script:webState = 'waiting_port'
    $script:webPortDeadline = (Get-Date).AddSeconds(120)
    $script:webNextHeartbeat = (Get-Date).AddSeconds(15)
}

function Start-WebLane {
    if ($SkipWeb) { return }
    $script:npmCommand = if ($env:OS -eq 'Windows_NT') {
        Get-Command npm.cmd -ErrorAction SilentlyContinue
    } else {
        Get-Command npm -ErrorAction SilentlyContinue
    }
    if (-not $script:npmCommand) {
        $script:npmCommand = Get-Command npm.cmd -ErrorAction SilentlyContinue
    }
    if (-not $script:npmCommand) {
        $script:npmCommand = Get-Command npm -ErrorAction SilentlyContinue
    }
    if (-not $script:npmCommand) {
        Stop-PartialStack
        throw "npm was not found on PATH. Install Node.js/npm, then rerun this script."
    }

    $script:webStopwatch = [System.Diagnostics.Stopwatch]::StartNew()
    if (Test-PortListening -Port $WebPort) {
        $owned = $processes |
            Where-Object { $_.name -eq 'web' -and $_.port -eq $WebPort -and (Test-TrackedProcess -Entry $_) } |
            Select-Object -First 1
        if ($owned) {
            Write-Host ("[web] already running for this workspace on port {0}" -f $WebPort) -ForegroundColor Yellow
            $script:webState = 'waiting_http'
            return
        }
        Stop-PartialStack
        throw "[web] cannot start: port $WebPort is owned by an untracked process. Reallocate this app's ports and retry."
    }

    if ($ForceClean) {
        Write-Phase 'web: cleaning node_modules and .next...'
        foreach ($cleanDir in @((Join-Path $webDir 'node_modules'), (Join-Path $webDir '.next'))) {
            if (Test-Path -LiteralPath $cleanDir) {
                Remove-Item -Recurse -Force -LiteralPath $cleanDir
            }
        }
    }

    $nextBin = if ($env:OS -eq 'Windows_NT') {
        Join-Path $webDir 'node_modules\.bin\next.cmd'
    } else {
        Join-Path $webDir 'node_modules/.bin/next'
    }
    $webNeedsInstall = $ForceClean -or
        (-not (Test-Path -LiteralPath $nextBin)) -or
        (-not (Test-Path -LiteralPath (Join-Path $webDir 'node_modules/next/dist/bin/next')))

    if ($webNeedsInstall) {
        $script:webInstallStopwatch = [System.Diagnostics.Stopwatch]::StartNew()
        $script:webNextHeartbeat = (Get-Date).AddSeconds(15)
        $installOut = Join-Path $LogDir 'web-install.out.log'
        $installErr = Join-Path $LogDir 'web-install.err.log'
        Write-Phase 'web: installing npm dependencies...'
        $installParams = @{
            FilePath               = $script:npmCommand.Source
            ArgumentList           = @('install', '--prefer-offline', '--no-audit', '--no-fund')
            WorkingDirectory       = $webDir
            RedirectStandardOutput = $installOut
            RedirectStandardError  = $installErr
            PassThru               = $true
        }
        if ($env:OS -eq 'Windows_NT') {
            $installParams['WindowStyle'] = 'Hidden'
        }
        $script:webInstallProc = Start-Process @installParams
        $null = $script:webInstallProc.Handle
        $script:webState = 'installing'
    } else {
        Write-Phase ("web: npm dependencies ready (0.0s); starting Next.js on port {0}..." -f $WebPort)
        Start-WebDevServer
    }
}

function Advance-WebStartup {
    if ($SkipWeb -or $script:webState -in @('skipped', 'ready')) {
        return
    }

    if ($script:webState -eq 'installing') {
        if ($script:webInstallProc.HasExited) {
            $script:webInstallProc.WaitForExit()
            $installExit = $script:webInstallProc.ExitCode
            $script:webInstallProc = $null
            if ($installExit -ne 0) {
                foreach ($logPath in @((Join-Path $LogDir 'web-install.out.log'), (Join-Path $LogDir 'web-install.err.log'))) {
                    if (Test-Path -LiteralPath $logPath) {
                        Write-Host "--- tail: $logPath ---" -ForegroundColor Red
                        Get-Content -LiteralPath $logPath -Tail 40 | Write-Host
                    }
                }
                Stop-PartialStack
                throw "The web app's npm dependencies failed to install (exit $installExit). The local stack was stopped."
            }
            $installElapsed = Format-Elapsed $script:webInstallStopwatch
            Write-Phase ("web: npm dependencies ready ({0}); starting Next.js on port {1}..." -f $installElapsed, $WebPort)
            Start-WebDevServer
        } elseif ((Get-Date) -ge $script:webNextHeartbeat) {
            Write-Phase ("web: installing npm dependencies ({0})..." -f (Format-Elapsed $script:webInstallStopwatch))
            $script:webNextHeartbeat = (Get-Date).AddSeconds(15)
        }
    }

    if ($script:webState -eq 'waiting_port') {
        if (Test-PortListening -Port $WebPort) {
            Write-Host ("[web] READY on port {0}" -f $WebPort) -ForegroundColor Green
            $script:webState = 'waiting_http'
        } else {
            $webEntry = $processes | Where-Object name -EQ 'web' | Select-Object -First 1
            if ($webEntry -and $webEntry.pid -and -not (Get-Process -Id $webEntry.pid -ErrorAction SilentlyContinue)) {
                Write-Host ("[web] process exited before opening port {0}" -f $WebPort) -ForegroundColor Red
                foreach ($logPath in @($webEntry.log, $webEntry.errlog)) {
                    if ($logPath -and (Test-Path -LiteralPath $logPath)) {
                        Write-Host "--- tail: $logPath ---" -ForegroundColor Red
                        Get-Content -LiteralPath $logPath -Tail 40 | Write-Host
                    }
                }
                Stop-PartialStack
                throw "The web app failed to start; see the log tails above."
            }
            if ((Get-Date) -ge $script:webPortDeadline) {
                Write-Host ("[web] FAILED to listen on port {0} within 120s" -f $WebPort) -ForegroundColor Red
                if ($webEntry) {
                    foreach ($logPath in @($webEntry.log, $webEntry.errlog)) {
                        if ($logPath -and (Test-Path -LiteralPath $logPath)) {
                            Write-Host "--- tail: $logPath ---" -ForegroundColor Red
                            Get-Content -LiteralPath $logPath -Tail 40 | Write-Host
                        }
                    }
                }
                Stop-PartialStack
                throw "The web app failed to start; see the log tails above."
            }
            if ((Get-Date) -ge $script:webNextHeartbeat) {
                Write-Phase ("web: waiting for Next.js on port {0} ({1})..." -f $WebPort, (Format-Elapsed $script:webStopwatch))
                $script:webNextHeartbeat = (Get-Date).AddSeconds(15)
            }
        }
    }

    if ($script:webState -eq 'waiting_http') {
        if (-not (Wait-WebHttpReady)) {
            foreach ($logPath in @((Join-Path $LogDir 'web.out.log'), (Join-Path $LogDir 'web.err.log'))) {
                if (Test-Path -LiteralPath $logPath) {
                    Get-Content -LiteralPath $logPath -Tail 40 | Write-Host
                }
            }
            Stop-PartialStack
            throw "The web app failed HTTP readiness."
        }
        Write-Phase ("web: listening on http://127.0.0.1:{0} ({1})" -f $WebPort, (Format-Elapsed $script:webStopwatch))
        $script:webState = 'ready'
    }
}

function Complete-WebStartup {
    if ($SkipWeb) { return }
    while ($script:webState -ne 'ready') {
        Advance-WebStartup
        if ($script:webState -ne 'ready') {
            Start-Sleep -Milliseconds 150
        }
    }
}

$azuriteEntryPoint = $null
$nodeCommand = $null
if (-not $SkipSkills) {
    if ($env:OS -eq 'Windows_NT') {
        $azuriteCommand = Get-Command azurite.cmd -ErrorAction SilentlyContinue
        if (-not $azuriteCommand) {
            throw "Azurite is required by the Hosted Skills. Install it with 'npm install -g azurite', then rerun this script."
        }
        $azuriteEntryPoint = Join-Path (Split-Path -Parent $azuriteCommand.Source) 'node_modules\azurite\dist\src\azurite.js'
        $nodeCommand = Get-Command node.exe -ErrorAction SilentlyContinue
        if (-not $nodeCommand -or -not (Test-Path $azuriteEntryPoint)) {
            throw "Azurite is installed but its Node entry point could not be resolved. Reinstall it with 'npm install -g azurite'."
        }
    } else {
        $azuriteCommand = Get-Command azurite -ErrorAction SilentlyContinue
        if (-not $azuriteCommand) {
            throw "Azurite is required by the Hosted Skills. Install it with 'npm install -g azurite', then rerun this script."
        }
    }
}

if (-not $SkipAgent) {
    $agentEnvPath = Join-Path $RepoRoot 'src/agent/.env'
    if (-not (Test-Path -LiteralPath $agentEnvPath)) {
        Stop-PartialStack
        throw "src/agent/.env is missing. New git worktrees do not inherit gitignored Azure state or environment files. Copy .azure and the .env/local.settings.json files from an already-provisioned sibling worktree, or run 'azd provision' in infra-ai-gateway for this worktree."
    }
}

try {
    Start-WebLane

    if (-not $SkipSkills) {
        foreach ($target in @(
            [pscustomobject]@{ name = 'azurite'; port = $AzuriteBlobPort },
            [pscustomobject]@{ name = 'azurite-queue'; port = $AzuriteQueuePort },
            [pscustomobject]@{ name = 'azurite-table'; port = $AzuriteTablePort }
        )) {
            if (Test-PortListening -Port $target.port) {
                $owned = $processes |
                    Where-Object { $_.name -eq $target.name -and $_.port -eq $target.port -and (Test-TrackedProcess -Entry $_) } |
                    Select-Object -First 1
                if (-not $owned) {
                    Stop-PartialStack
                    throw "[$($target.name)] port $($target.port) is owned by an untracked process. Reallocate this app's ports and retry."
                }
            }
        }

        $azuriteSw = [System.Diagnostics.Stopwatch]::StartNew()
        Write-Phase ("azurite: starting storage emulator on ports {0}, {1}, {2}..." -f $AzuriteBlobPort, $AzuriteQueuePort, $AzuriteTablePort)
        if ($env:OS -eq 'Windows_NT') {
            $azuriteProcess = Start-Tracked -Name 'azurite' -WorkingDirectory $RepoRoot `
                -FilePath $nodeCommand.Source `
                -ArgumentList @(
                    $azuriteEntryPoint,
                    '--silent',
                    '--inMemoryPersistence',
                    '--skipApiVersionCheck',
                    '--disableTelemetry',
                    '--blobPort', "$AzuriteBlobPort",
                    '--queuePort', "$AzuriteQueuePort",
                    '--tablePort', "$AzuriteTablePort"
                ) -Port $AzuriteBlobPort
        } else {
            $azuriteProcess = Start-Tracked -Name 'azurite' -WorkingDirectory $RepoRoot `
                -FilePath $azuriteCommand.Source `
                -ArgumentList @(
                    '--silent',
                    '--inMemoryPersistence',
                    '--skipApiVersionCheck',
                    '--disableTelemetry',
                    '--blobPort', "$AzuriteBlobPort",
                    '--queuePort', "$AzuriteQueuePort",
                    '--tablePort', "$AzuriteTablePort"
                ) -Port $AzuriteBlobPort
        }
        Add-TrackedAlias -Name 'azurite-queue' -Port $AzuriteQueuePort -Source $azuriteProcess
        Add-TrackedAlias -Name 'azurite-table' -Port $AzuriteTablePort -Source $azuriteProcess
        if (
            -not (Wait-PortListening -Name 'azurite' -Port $AzuriteBlobPort -TimeoutSeconds 120 -PhaseLabel 'azurite') -or
            -not (Wait-PortListening -Name 'azurite-queue' -Port $AzuriteQueuePort -TimeoutSeconds 120 -PhaseLabel 'azurite') -or
            -not (Wait-PortListening -Name 'azurite-table' -Port $AzuriteTablePort -TimeoutSeconds 120 -PhaseLabel 'azurite')
        ) {
            Stop-PartialStack
            throw "Azurite failed to start. Stopping partial stack."
        }
        Write-Phase ("azurite: ready on ports {0}, {1}, {2} ({3})" -f $AzuriteBlobPort, $AzuriteQueuePort, $AzuriteTablePort, (Format-Elapsed $azuriteSw))
    }

    if (-not $SkipSkills) {
    $azuriteAccountName = 'devstoreaccount1'
    $azuriteAccountKey = 'Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw=='
    $storageConnectionString = "DefaultEndpointsProtocol=http;AccountName=$azuriteAccountName;AccountKey=$azuriteAccountKey;BlobEndpoint=http://127.0.0.1:$AzuriteBlobPort/$azuriteAccountName;QueueEndpoint=http://127.0.0.1:$AzuriteQueuePort/$azuriteAccountName;TableEndpoint=http://127.0.0.1:$AzuriteTablePort/$azuriteAccountName;"
    $agentEnvFile = Join-Path $RepoRoot 'src/agent/.env'
    $gatewayEndpoint = $null
    $gatewayKey = $null
    $gatewayModel = $null
    if (Test-Path $agentEnvFile) {
        $envLines = Get-Content $agentEnvFile
        foreach ($line in $envLines) {
            if ($line -match '^\s*AZURE_AI_GATEWAY_ENDPOINT\s*=\s*"?([^"]+)"?\s*$') { $gatewayEndpoint = $Matches[1].TrimEnd('/') }
            if ($line -match '^\s*AZURE_AI_GATEWAY_API_KEY\s*=\s*"?([^"]+)"?\s*$') { $gatewayKey = $Matches[1] }
        }
        foreach ($modelKey in @('AZURE_AI_GATEWAY_MINI_MODEL', 'AZURE_AI_GATEWAY_MODEL', 'AI_GATEWAY_MODEL', 'OPENAI_MODEL')) {
            foreach ($line in $envLines) {
                if ($line -match "^\s*$modelKey\s*=\s*`"?([^`"]+)`"?\s*$") {
                    $gatewayModel = $Matches[1].Trim()
                    break
                }
            }
            if ($gatewayModel) { break }
        }
    }

    foreach ($name in $Skills.Keys) {
        $port = $Skills[$name]
        $skillDir = Join-Path $RepoRoot "src/skills/$name"
        $localSettings = Join-Path $skillDir 'local.settings.json'
        $localSettingsExample = Join-Path $skillDir 'local.settings.json.example'

        if (-not (Test-Path $localSettings)) {
            if (-not $gatewayEndpoint -or -not $gatewayKey) {
                Stop-PartialStack
                throw "[$name] missing worktree-local gateway configuration. New git worktrees do not inherit gitignored .azure, src/agent/.env, or skill local.settings.json files. Copy them from an already-provisioned sibling worktree, or run 'azd provision' in infra-ai-gateway for this worktree."
            }
            Write-Host ("[{0}] no local.settings.json yet - creating one from the .example, filled in from src/agent/.env..." -f $name) -ForegroundColor DarkCyan
            $settingsJson = Get-Content $localSettingsExample -Raw
            $settingsJson = $settingsJson.Replace('<AZURE_AI_GATEWAY_ENDPOINT>', $gatewayEndpoint).Replace('<AZURE_AI_GATEWAY_API_KEY>', $gatewayKey)
            Set-Content -Path $localSettings -Value $settingsJson
        }

        try {
            $settings = Get-Content $localSettings -Raw | ConvertFrom-Json
            if (-not $settings.Values) {
                $settings | Add-Member -NotePropertyName Values -NotePropertyValue ([pscustomobject]@{})
            }
            if ($settings.Values.PSObject.Properties.Name -contains 'AzureWebJobsStorage') {
                $settings.Values.AzureWebJobsStorage = $storageConnectionString
            } else {
                $settings.Values | Add-Member -NotePropertyName AzureWebJobsStorage -NotePropertyValue $storageConnectionString
            }
            if ($settings.Values.AZURE_FUNCTIONS_AGENTS_PROVIDER -ne 'foundry') {
                if ($gatewayEndpoint -and (-not $settings.Values.OPENAI_BASE_URL -or $settings.Values.OPENAI_BASE_URL -like '*<AZURE_AI_GATEWAY_ENDPOINT>*' -or $settings.Values.AZURE_FUNCTIONS_AGENTS_PROVIDER -eq 'openai')) {
                    $settings.Values | Add-Member -NotePropertyName OPENAI_BASE_URL -NotePropertyValue "$gatewayEndpoint/default/models/openai/v1/" -Force
                }
                if ($gatewayKey -and (-not $settings.Values.OPENAI_CUSTOM_HEADERS -or $settings.Values.OPENAI_CUSTOM_HEADERS -like '*<AZURE_AI_GATEWAY_API_KEY>*' -or $settings.Values.AZURE_FUNCTIONS_AGENTS_PROVIDER -eq 'openai')) {
                    $settings.Values | Add-Member -NotePropertyName OPENAI_CUSTOM_HEADERS -NotePropertyValue "Api-Key: $gatewayKey" -Force
                }
                if ($gatewayModel -and (-not $settings.Values.AZURE_FUNCTIONS_AGENTS_MODEL -or $settings.Values.AZURE_FUNCTIONS_AGENTS_MODEL -like '*<*' -or $settings.Values.AZURE_FUNCTIONS_AGENTS_PROVIDER -eq 'openai')) {
                    $settings.Values | Add-Member -NotePropertyName AZURE_FUNCTIONS_AGENTS_MODEL -NotePropertyValue $gatewayModel -Force
                }
            }
            $settings | ConvertTo-Json -Depth 20 | Set-Content -Path $localSettings -Encoding utf8
        } catch {
            Stop-PartialStack
            throw "[$name] could not update local.settings.json for the selected Azurite ports: $($_.Exception.Message)"
        }

        function Resolve-DealerFuncCommand {
            $userFunc = Join-Path $HOME '.azure-functions\func.exe'
            if (Test-Path -LiteralPath $userFunc) { return $userFunc }
            foreach ($candidateName in @('func.cmd', 'func.exe', 'func')) {
                $cmd = Get-Command $candidateName -All -ErrorAction SilentlyContinue
                foreach ($entry in @($cmd)) {
                    if (-not $entry -or -not $entry.Source) { continue }
                    $src = [string]$entry.Source
                    if ($src -like '*\Azure Functions Core Tools\func.exe') {
                        $kvDll = Join-Path (Split-Path -Parent $src) 'Azure.Security.KeyVault.Secrets.dll'
                        if (-not (Test-Path -LiteralPath $kvDll)) { continue }
                    }
                    return $src
                }
            }
            return $null
        }
        $funcCommand = if ($env:OS -eq 'Windows_NT') { Resolve-DealerFuncCommand } else { 'func' }
        if (-not $funcCommand) {
            Stop-PartialStack
            throw "[$name] Azure Functions Core Tools ('func') is required to start Dealership Hosted Skills. Install Azure Functions Core Tools v4 and retry."
        }
        $funcVer = (& $funcCommand --version 2>$null | Out-String).Trim()
        $extraFuncFlags = if ($funcVer.StartsWith('5.')) { @('--no-tui', '--no-azurite', '--offline') } else { @() }
        $reqPath = Join-Path $skillDir 'requirements.txt'
        $reqStashPath = Join-Path $skillDir '.requirements.azd.bak'
        $originalTemp = $env:TEMP
        $originalTmp = $env:TMP
        if ($ForceClean -and (Test-Path -LiteralPath (Join-Path $skillDir '.venv'))) {
            Remove-Item -Recurse -Force -LiteralPath (Join-Path $skillDir '.venv')
        }
        $skillSw = [System.Diagnostics.Stopwatch]::StartNew()
        Write-Phase ("skill/{0}: starting Functions host on port {1}..." -f $name, $port)
        for ($attempt = 1; $attempt -le 2; $attempt++) {
            $skillReady = $false
            try {
                try {
                    if ($env:OS -eq 'Windows_NT') {
                        # Core Tools stores local host secrets under the temp directory.
                        $skillTemp = Join-Path $RepoRoot ".dev-temp\$name"
                        New-Item -ItemType Directory -Force -Path $skillTemp | Out-Null
                        $env:TEMP = $skillTemp
                        $env:TMP = $skillTemp
                    }
                    if ($funcVer.StartsWith('5.') -and (Test-Path -LiteralPath (Join-Path $skillDir 'pyproject.toml')) -and (Test-Path -LiteralPath $reqPath)) {
                        Move-Item -Force -LiteralPath $reqPath -Destination $reqStashPath
                    }
                    $skillProcess = Start-Tracked -Name $name -WorkingDirectory $skillDir -FilePath 'uv' `
                        -ArgumentList (@('run', $funcCommand, 'start', '--port', "$port") + $extraFuncFlags) -Port $port
                } finally {
                    $env:TEMP = $originalTemp
                    $env:TMP = $originalTmp
                }
                $skillReady = Wait-PortListening -Name $name -Port $port -TimeoutSeconds 120 -PhaseLabel "skill/$name"
            } finally {
                if ((Test-Path -LiteralPath $reqStashPath) -and -not (Test-Path -LiteralPath $reqPath)) {
                    Move-Item -Force -LiteralPath $reqStashPath -Destination $reqPath
                }
            }
            if ($skillReady) {
                Write-Phase ("skill/{0}: listening on http://127.0.0.1:{1} ({2})" -f $name, $port, (Format-Elapsed $skillSw))
                break
            }
            if (
                $attempt -eq 1 -and -not (Test-TrackedProcess -Entry $skillProcess) -and
                (Select-String -LiteralPath $skillProcess.errlog -SimpleMatch "Value cannot be null. (Parameter 'provider')" -Quiet)
            ) {
                $null = $processes.Remove($skillProcess)
                Save-ProcessState
                Write-Warning "[$name] Azure Functions Core Tools reported a startup provider error. Retrying once."
                continue
            }
            Stop-PartialStack
            throw "[$name] failed to start. Stopping partial stack; see the log tails above."
        }
    }
}

    if (-not $SkipAgent) {
        $agentDir = Join-Path $RepoRoot 'src/agent'
        if ($ForceClean -and (Test-Path -LiteralPath (Join-Path $agentDir '.venv'))) {
            Remove-Item -Recurse -Force -LiteralPath (Join-Path $agentDir '.venv')
        }
        $agentSw = [System.Diagnostics.Stopwatch]::StartNew()
        if (-not (Test-Path -LiteralPath (Join-Path $agentDir '.venv'))) {
            Write-Phase 'agent: syncing Python environment...'
        }
        Write-Phase ("agent: starting deal-finder on port {0}..." -f $AgentPort)
        $agentEnvironmentVariables = @(
            'OTEL_EXPORTER_OTLP_ENDPOINT',
            'OTEL_EXPORTER_OTLP_PROTOCOL',
            'OTEL_EXPORTER_OTLP_TRACES_PROTOCOL',
            'OTEL_EXPORTER_OTLP_METRICS_PROTOCOL',
            'PYTHONIOENCODING'
        )
        $agentEnvironmentValues = @{}
        foreach ($variable in $agentEnvironmentVariables) {
            $agentEnvironmentValues[$variable] = [Environment]::GetEnvironmentVariable($variable, 'Process')
            [Environment]::SetEnvironmentVariable($variable, $null, 'Process')
        }
        [Environment]::SetEnvironmentVariable('PYTHONIOENCODING', 'utf-8:backslashreplace', 'Process')
        try {
            $null = Start-Tracked -Name 'agent' -WorkingDirectory $agentDir -FilePath 'uv' `
                -ArgumentList @('run', 'main.py') -Port $AgentPort
        } finally {
            foreach ($variable in $agentEnvironmentVariables) {
                [Environment]::SetEnvironmentVariable($variable, $agentEnvironmentValues[$variable], 'Process')
            }
        }
        if (-not (Wait-PortListening -Name 'agent' -Port $AgentPort -TimeoutSeconds 180 -PhaseLabel 'agent')) {
            Stop-PartialStack
            throw "The deal-finder agent failed to start. Stopping partial stack; see the log tails above."
        }
        Write-Phase ("agent: listening on http://127.0.0.1:{0} ({1})" -f $AgentPort, (Format-Elapsed $agentSw))
    }

    Complete-WebStartup
} catch {
    Stop-PartialStack
    throw
} finally {
    Stop-WebInstall
    Restore-SkillRequirements
}

Save-ProcessState

Write-Host ""
Write-Host "=== dev-start summary ===" -ForegroundColor Green
$processes | ForEach-Object {
    $status = if ($_.skipped) { "SKIPPED ($($_.skipped))" }
              elseif ($_.preexisting) { "ALREADY RUNNING (not started by this script)" }
              elseif ($_.started) { "STARTED pid=$($_.pid)" }
              else { "UNKNOWN" }
    "{0,-18} port {1,-6} {2}" -f $_.name, $_.port, $status
} | Write-Host

Write-Host ""
Write-Host "Endpoints:" -ForegroundColor Green
Write-Host ("  {0,-18} http://127.0.0.1:{1} (Blob Storage emulator)" -f 'azurite', $AzuriteBlobPort)
Write-Host ("  {0,-18} http://127.0.0.1:{1} (Queue Storage emulator)" -f 'azurite-queue', $AzuriteQueuePort)
Write-Host ("  {0,-18} http://127.0.0.1:{1} (Table Storage emulator)" -f 'azurite-table', $AzuriteTablePort)
foreach ($name in $Skills.Keys) {
    Write-Host ("  {0,-18} http://localhost:{1}/runtime/webhooks/mcp" -f $name, $Skills[$name])
}
Write-Host ("  {0,-18} http://127.0.0.1:{1}/responses" -f 'agent', $AgentPort)
Write-Host ("  {0,-18} http://localhost:{1}" -f 'web', $WebPort)

Write-Host ""
Write-Host "Logs: $LogDir  (tail with: Get-Content <file> -Wait -Tail 40)" -ForegroundColor Green
Write-Host "State: $StateFile" -ForegroundColor Green
Write-Host "Watch the agent log for 'CONNECTED, discovered N tool(s)' or 'FAILED to connect' per skill." -ForegroundColor Green
Write-Host "Stop everything this script started with: .\scripts\dev-stop.ps1" -ForegroundColor Green
