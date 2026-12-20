# Keeps the listener running without you: it starts (hidden) when you sign in to Windows, and every 10 minutes
# Windows checks it's still running and starts it again if it isn't (after a crash, a lost connection that
# ended it, or Task Manager). If it's already running, the check does nothing. Its messages go to listener.log.
#
#   powershell -ExecutionPolicy Bypass -File autostart.ps1            set it up (or update it)
#   powershell -ExecutionPolicy Bypass -File autostart.ps1 -Remove    turn it off
#
# It runs as you, only while you're signed in, so it uses your listener\.env settings. No administrator needed.
param([switch]$Remove)

$name = 'Melbourne tracker listener'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$pythonw = Join-Path (Split-Path -Parent $here) '.venv\Scripts\pythonw.exe'

if ($Remove) {
    Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed '$name'. A listener already running keeps going until you stop it or sign out."
    return
}
if (-not (Test-Path $pythonw)) { throw "Python not found at $pythonw. Set up the web\.venv folder first (see the README)." }
if (-not (Test-Path (Join-Path $here '.env'))) { throw "listener\.env is missing. Copy settings.example.txt to .env and fill it in first." }

$action = New-ScheduledTaskAction -Execute $pythonw -Argument '"listener.py"' -WorkingDirectory $here
$atLogon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$check = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 10) -RepetitionDuration (New-TimeSpan -Days 3650)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $name -Action $action -Trigger @($atLogon, $check) -Settings $settings -Principal $principal `
    -Description 'Starts the Melbourne property tracker listener and restarts it if it stops. Remove with autostart.ps1 -Remove.' -Force | Out-Null
Start-ScheduledTask -TaskName $name
Write-Host "Set up '$name'. The listener is starting in the background now (if it isn't already running)."
Write-Host "Its log: $(Join-Path $here 'listener.log')"
Write-Host "If you also start it yourself in a window, the second copy notices and stops, so reviews are never done twice."
