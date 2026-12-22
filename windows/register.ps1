#Requires -Version 7.2
# Run once in the intended interactive user's session, after reserving the URL.
$ErrorActionPreference = 'Stop'
$action = New-ScheduledTaskAction -Execute "$PSHOME\pwsh.exe" -Argument ('-NoProfile -WindowStyle Hidden -File "{0}\winvm-bridge.ps1"' -f $PSScriptRoot)
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([timespan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName 'WinVM Desktop' -Action $action -Trigger $trigger -Principal $principal -Settings $settings
Start-ScheduledTask -TaskName 'WinVM Desktop'
