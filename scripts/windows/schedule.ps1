param(
    [ValidateSet('Install', 'Status', 'Remove')][string]$Action = 'Status',
    [ValidateRange(0,23)][int]$Hour = 18,
    [ValidateRange(0,59)][int]$Minute = 10
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).ProviderPath
$taskName = 'ResearchDesk-DailyCollection'
$existingTask = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($existingTask -and ($existingTask.Actions.WorkingDirectory -ne $projectRoot)) {
    throw 'A task with this name belongs to another directory. No changes made.'
}
if ($Action -eq 'Status') {
    if ($existingTask) {
        $taskInfo = Get-ScheduledTaskInfo -TaskName $taskName
        @{registered=$true; enabled=($existingTask.State -ne 'Disabled'); next_run=$taskInfo.NextRunTime.ToString('yyyy-MM-dd HH:mm'); last_result=$taskInfo.LastTaskResult} | ConvertTo-Json -Compress
    } else {
        @{registered=$false} | ConvertTo-Json -Compress
    }
    exit
}
if ($Action -eq 'Remove') {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    exit
}
if (-not (Test-Path -LiteralPath (Join-Path $projectRoot 'config/collection_jobs.json'))) {
    throw 'Create config/collection_jobs.json from config/collection_jobs.example.json first.'
}
$pythonExe = Join-Path $projectRoot '.venv\Scripts\pythonw.exe'
$scriptPath = Join-Path $projectRoot 'scheduled_collect.py'
$jobAction = New-ScheduledTaskAction -Execute $pythonExe -Argument ('"{0}"' -f $scriptPath) -WorkingDirectory $projectRoot
$trigger = New-ScheduledTaskTrigger -Daily -At ([datetime]::Today.AddHours($Hour).AddMinutes($Minute))
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 6) -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 15)
$principal = New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $taskName -Action $jobAction -Trigger $trigger -Settings $settings -Principal $principal -Description 'Research Desk automated collection, analysis, checks and report publication while signed in.' -Force | Select-Object TaskName,State
