# setup_scheduler.ps1
# Registers Market Research Pipeline as a Windows Task Scheduler task.
# Runs pipeline.py every 2 days at 03:00.
# Run this script once as Administrator.

$python   = (Get-Command python).Source
$script   = "$PSScriptRoot\pipeline.py"
$workdir  = $PSScriptRoot
$taskname = "MarketResearchPipeline"
$logfile  = "$PSScriptRoot\scheduler.log"

# Wrapper: cd into script dir so relative paths work, then run
$command  = "cmd /c cd /d `"$workdir`" && `"$python`" `"$script`" >> `"$logfile`" 2>&1"

$action   = New-ScheduledTaskAction `
    -Execute "cmd.exe" `
    -Argument "/c cd /d `"$workdir`" && `"$python`" `"$script`" >> `"$logfile`" 2>&1" `

$trigger  = New-ScheduledTaskTrigger -Daily -DaysInterval 2 -At "03:00"

$settings = New-ScheduledTaskSettingsSet `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1) `
    -StartWhenAvailable `
    -WakeToRun $false

Register-ScheduledTask `
    -TaskName $taskname `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -RunLevel Highest `
    -Force

Write-Host ""
Write-Host "Task '$taskname' registered."
Write-Host "Runs every 2 days at 03:00."
Write-Host ""
Write-Host "To run immediately for testing:"
Write-Host "  Start-ScheduledTask -TaskName '$taskname'"
Write-Host ""
Write-Host "To remove the task:"
Write-Host "  Unregister-ScheduledTask -TaskName '$taskname' -Confirm:`$false"
