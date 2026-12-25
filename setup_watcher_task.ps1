# Registers the 5 Windows Task Scheduler jobs for @cricketcodes (IST local time).
# DO NOT RUN until after dry-run and billing smoke tests pass!
# Usage: .\setup_watcher_task.ps1

$ErrorActionPreference = "Stop"
$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PythonExe = (Get-Command python).Source
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew

function Register-CricketTask {
    param(
        [string]$Name,
        [string]$TaskArgs,
        [object]$Trigger
    )
    $Action = New-ScheduledTaskAction -Execute $PythonExe -Argument $TaskArgs -WorkingDirectory $ProjectDir
    Register-ScheduledTask -TaskName $Name -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null
    Write-Host "Registered $Name -> $TaskArgs" -ForegroundColor Green
}

# 1. CricketWeb_ESPN_RSS: every 5 min, 24/7
$T1 = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes 5) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
Register-CricketTask -Name "CricketWeb_ESPN_RSS" `
    -TaskArgs "-u `"$ProjectDir\pipeline\watch_web_news.py`" --once --max-age-hours 2 --publish" `
    -Trigger $T1

# 2. CricketIG_PriorityDay: every 5 min, 08:00-23:59 IST
$T2 = New-ScheduledTaskTrigger -Daily -At "08:00"
$T2.Repetition = (New-ScheduledTaskTrigger -Once -At "08:00" -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration (New-TimeSpan -Hours 15 -Minutes 59)).Repetition
Register-CricketTask -Name "CricketIG_PriorityDay" `
    -TaskArgs "-u `"$ProjectDir\pipeline\watch_ig_pages.py`" --once --group priority --max-age-hours 2 --publish" `
    -Trigger $T2

# 3. CricketIG_PriorityNight: every 60 min, 00:00-07:59 IST
$T3 = New-ScheduledTaskTrigger -Daily -At "00:00"
$T3.Repetition = (New-ScheduledTaskTrigger -Once -At "00:00" -RepetitionInterval (New-TimeSpan -Minutes 60) -RepetitionDuration (New-TimeSpan -Hours 7 -Minutes 59)).Repetition
Register-CricketTask -Name "CricketIG_PriorityNight" `
    -TaskArgs "-u `"$ProjectDir\pipeline\watch_ig_pages.py`" --once --group priority --max-age-hours 3 --publish" `
    -Trigger $T3

# 4. CricketIG_Official: every 2 hrs, 08:00-22:00 IST
$T4 = New-ScheduledTaskTrigger -Daily -At "08:00"
$T4.Repetition = (New-ScheduledTaskTrigger -Once -At "08:00" -RepetitionInterval (New-TimeSpan -Hours 2) -RepetitionDuration (New-TimeSpan -Hours 14)).Repetition
Register-CricketTask -Name "CricketIG_Official" `
    -TaskArgs "-u `"$ProjectDir\pipeline\watch_ig_pages.py`" --once --group official --max-age-hours 4 --publish" `
    -Trigger $T4

# 5. CricketIG_TopReels: every 60 min, 08:00-23:00 IST
$T5 = New-ScheduledTaskTrigger -Daily -At "08:00"
$T5.Repetition = (New-ScheduledTaskTrigger -Once -At "08:00" -RepetitionInterval (New-TimeSpan -Minutes 60) -RepetitionDuration (New-TimeSpan -Hours 15)).Repetition
Register-CricketTask -Name "CricketIG_TopReels" `
    -TaskArgs "-u `"$ProjectDir\pipeline\watch_ig_pages.py`" --once --group reels --reel-window-mins 90 --reel-min-age-mins 15 --rank-by velocity --publish" `
    -Trigger $T5

Write-Host "`nAll 5 @cricketcodes scheduled tasks registered!" -ForegroundColor Cyan
