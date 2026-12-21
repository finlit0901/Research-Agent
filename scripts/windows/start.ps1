param([switch]$NoBrowser)
$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).ProviderPath
Set-Location -LiteralPath $projectRoot
$pythonExe = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonExe)) {
    python -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw 'Python 3.11+ is required.' }
    & $pythonExe -m pip install -r requirements/base.lock.txt
    if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
}
if (-not (Test-Path -LiteralPath '.env')) {
    Copy-Item -LiteralPath '.env.example' -Destination '.env'
    throw 'Set DATABASE_URL in .env, then run start.bat again.'
}
& $pythonExe -c 'import fastapi, uvicorn'
if ($LASTEXITCODE -ne 0) {
    & $pythonExe -m pip install -r requirements/base.lock.txt
    if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
}
function Test-Reader {
    try {
        $result = Invoke-RestMethod -Uri 'http://127.0.0.1:8501/api/health' -TimeoutSec 2
        return $result.service -eq 'research-desk'
    } catch { return $false }
}
if (-not (Test-Reader)) {
    $logDir = Join-Path $projectRoot 'data\runs\logs'
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
    $appPath = Join-Path $projectRoot 'app.py'
    $serverProcess = Start-Process -FilePath $pythonExe -ArgumentList @(('"{0}"' -f $appPath)) -WorkingDirectory $projectRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $logDir 'web.log') -RedirectStandardError (Join-Path $logDir 'web.error.log')
    Set-Content -LiteralPath (Join-Path $logDir 'server.pid') -Value $serverProcess.Id
    for ($attempt = 0; $attempt -lt 20; $attempt++) {
        if (Test-Reader) { break }
        Start-Sleep -Milliseconds 500
        if ($serverProcess.HasExited) { throw 'Web server stopped. Check data/runs/logs/web.error.log.' }
    }
    if (-not (Test-Reader)) { throw 'Web server did not become ready. Check data/runs/logs/web.error.log.' }
}
if (-not $NoBrowser) { Start-Process 'http://127.0.0.1:8501' }
Write-Host 'Research Desk: http://127.0.0.1:8501'
Write-Host 'Read-only web server. Opening the app does not start collection or paid API calls.'
