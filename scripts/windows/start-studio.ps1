param([switch]$NoBrowser, [switch]$EnableExecution, [switch]$Restart,
      [ValidateRange(0.01,3)][double]$MaxUsd = 3.0)
$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).ProviderPath
Set-Location -LiteralPath $projectRoot
$pythonExe = Join-Path $projectRoot '.venv-studio\Scripts\python.exe'
$cliExe = Join-Path $projectRoot '.venv-studio\Scripts\langgraph.exe'
if (-not (Test-Path -LiteralPath $cliExe)) {
    throw 'Studio environment is missing. Follow the Studio setup section in README.md.'
}

# These are process-local settings. Do not alter the normal batch environment or .env.
$env:LANGSMITH_TRACING = 'false'
$env:LANGCHAIN_TRACING_V2 = 'false'
$env:RESEARCH_STUDIO_READ_ONLY = 'true'
$env:PYTHONUTF8 = '1'
$env:LANGGRAPH_CLI_NO_ANALYTICS = '1'
& $pythonExe -c "from dotenv import dotenv_values; import sys; e=dotenv_values('.env'); sys.exit(0 if e.get('LANGSMITH_API_KEY') else 1)"
if ($LASTEXITCODE -ne 0) { throw 'Set LANGSMITH_API_KEY in .env first.' }

function Test-Studio {
    try {
        $graph = Invoke-RestMethod -Uri 'http://127.0.0.1:2024/assistants/research_pipeline/graph' -TimeoutSec 3
        return @($graph.nodes | Where-Object { $_.id -eq 'DownloadPDF' }).Count -eq 1
    } catch { return $false }
}

$pidFile = Join-Path $projectRoot 'data\studio\server.pid'
$modeFile = Join-Path $projectRoot 'data\studio\server-mode.json'
if ($Restart -and (Test-Path -LiteralPath $pidFile)) {
    $studioServerId = [int](Get-Content -LiteralPath $pidFile)
    $studioProcess = Get-CimInstance Win32_Process -Filter "ProcessId = $studioServerId"
    if ($studioProcess) {
        $expectedEnvironment = Join-Path $projectRoot '.venv-studio'
        if ($studioProcess.ExecutablePath -notlike "$expectedEnvironment*" -and
            $studioProcess.CommandLine -notlike "*$expectedEnvironment*langgraph*") {
            throw 'Saved PID does not belong to this project Studio server. Restart stopped.'
        }
        & taskkill.exe /PID $studioServerId /T /F | Out-Null
    }
}
if (Test-Studio) {
    $existingMode = if (Test-Path -LiteralPath $modeFile) { Get-Content -LiteralPath $modeFile | ConvertFrom-Json } else { $null }
    if (-not $existingMode -or [bool]$existingMode.enabled -ne [bool]$EnableExecution) {
        throw 'Studio is already running in another mode. Add -Restart to change modes.'
    }
}
if (-not (Test-Studio)) {
    New-Item -ItemType Directory -Path (Join-Path $projectRoot 'data\studio') -Force | Out-Null
    if ($EnableExecution) {
        $env:RESEARCH_STUDIO_READ_ONLY = 'false'
        $env:RESEARCH_STUDIO_SESSION = [guid]::NewGuid().ToString()
        $sessionDirectory = Join-Path $projectRoot ('data\studio\sessions\' + $env:RESEARCH_STUDIO_SESSION)
        New-Item -ItemType Directory -Path $sessionDirectory -Force | Out-Null
        $policy = @{enabled=$true; daily_usd=$MaxUsd}
        $policy | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $sessionDirectory 'policy.json') -Encoding UTF8
    } else { $env:RESEARCH_STUDIO_SESSION = '' }
    $serverProcess = Start-Process -FilePath $cliExe -ArgumentList @(
        'dev', '--host', '127.0.0.1', '--port', '2024', '--no-reload', '--no-browser',
        '--allow-blocking', '--n-jobs-per-worker', '1'
    ) -WorkingDirectory $projectRoot -WindowStyle Hidden -PassThru `
      -RedirectStandardOutput (Join-Path $projectRoot 'data\studio\server.log') `
      -RedirectStandardError (Join-Path $projectRoot 'data\studio\server.error.log')
    Set-Content -LiteralPath (Join-Path $projectRoot 'data\studio\server.pid') -Value $serverProcess.Id
    @{enabled=[bool]$EnableExecution; session=$env:RESEARCH_STUDIO_SESSION; daily_usd=$MaxUsd} |
        ConvertTo-Json | Set-Content -LiteralPath $modeFile -Encoding UTF8
    for ($attempt = 0; $attempt -lt 40; $attempt++) {
        if (Test-Studio) { break }
        Start-Sleep -Milliseconds 500
        $serverProcess.Refresh()
        if ($serverProcess.HasExited) { throw 'Studio server stopped. Check data/studio/server.error.log.' }
    }
    if (-not (Test-Studio)) { throw 'Studio server did not become ready. Check data/studio/server.error.log.' }
}
$studioUrl = 'https://smith.langchain.com/studio/?baseUrl=http://127.0.0.1:2024'
if (-not $NoBrowser) { Start-Process $studioUrl }
Write-Host 'LangGraph API: http://127.0.0.1:2024'
Write-Host ('Studio: ' + $studioUrl)
if ($EnableExecution) {
    Write-Host "Graph: research_pipeline. Daily budget (KST): USD $MaxUsd. Max Companies: 0 for all, default 1."
    Write-Host 'Global scheduled jobs stay paused. Submit in Studio to start collection and analysis.'
} else {
    Write-Host 'Graphs: research_pipeline / research_monthly. Read-only mode; paid execution blocked.'
}
