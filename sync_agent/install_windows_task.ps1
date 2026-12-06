<#
.SYNOPSIS
  Registers the StoryZenic ZKTeco K40 LAN Sync Agent as a Windows Scheduled Task that runs at startup and every 5 minutes as SYSTEM.
  The agent code is copied to an Administrators/SYSTEM-only directory under %ProgramData% (the task never runs code from the checkout),
  and the device token and comm key are stored in ACL-restricted files, never on the task command line or inside the .cmd wrapper.
#>
param(
  [Parameter(Mandatory = $true)][string]$ErpUrl,
  [string]$DeviceToken = $env:DEVICE_TOKEN,
  [Parameter(Mandatory = $true)][string]$DeviceIp,
  [int]$DevicePort = 4370,
  [int]$DeviceCommKey = 0,
  [string]$DeviceTimezone = "Asia/Dhaka",
  [ValidateSet("tcp", "udp")][string]$Transport = "tcp",
  [string]$PythonExe = ""
)

if (-not $DeviceToken) {
  Write-Error "Set -DeviceToken or the DEVICE_TOKEN environment variable first."
  exit 1
}
if ($ErpUrl -notmatch '^https://[A-Za-z0-9.\-]+(:\d+)?(/[A-Za-z0-9._~/\-]*)?$' -and $ErpUrl -notmatch '^http://(localhost|127\.0\.0\.1)(:\d+)?(/[A-Za-z0-9._~/\-]*)?$') {
  Write-Error "ErpUrl must be https:// with a plain host and path (http:// is allowed only for localhost)."
  exit 1
}
if ($DeviceIp -notmatch '^[A-Za-z0-9.\-]{1,253}$') {
  Write-Error "DeviceIp must be an IPv4 address or hostname."
  exit 1
}
if ($DeviceTimezone -notmatch '^[A-Za-z0-9_+\-/]{1,64}$') {
  Write-Error "DeviceTimezone must be an IANA name such as Asia/Dhaka."
  exit 1
}
if ($DevicePort -lt 1 -or $DevicePort -gt 65535 -or $DeviceCommKey -lt 0 -or $DeviceCommKey -gt 999999) {
  Write-Error "DevicePort must be 1-65535 and DeviceCommKey 0-999999."
  exit 1
}
if (-not $PythonExe) {
  $cmd = Get-Command python -ErrorAction SilentlyContinue
  if (-not $cmd) { Write-Error "python was not found on PATH; pass -PythonExe with an absolute path."; exit 1 }
  $PythonExe = $cmd.Source
}
if (-not [System.IO.Path]::IsPathRooted($PythonExe) -or -not (Test-Path -LiteralPath $PythonExe -PathType Leaf) -or $PythonExe -match '["&%^<>|]') {
  Write-Error "PythonExe must be an existing absolute path without shell metacharacters."
  exit 1
}

$RepoRoot = (Resolve-Path "$PSScriptRoot\..").Path
$DataDir = Join-Path $env:ProgramData "StoryZenic\agent"
$AppDir = Join-Path $env:ProgramData "StoryZenic\agent-app"
New-Item -ItemType Directory -Force -Path $DataDir | Out-Null
New-Item -ItemType Directory -Force -Path $AppDir | Out-Null
& icacls $DataDir /inheritance:r /grant:r "SYSTEM:(OI)(CI)F" "Administrators:(OI)(CI)F" | Out-Null
& icacls $AppDir /inheritance:r /grant:r "SYSTEM:(OI)(CI)RX" "Administrators:(OI)(CI)F" | Out-Null

$AgentCopy = Join-Path $AppDir "sync_agent"
if (Test-Path -LiteralPath $AgentCopy) { Remove-Item -LiteralPath $AgentCopy -Recurse -Force }
Copy-Item -LiteralPath (Join-Path $RepoRoot "sync_agent") -Destination $AgentCopy -Recurse -Force
Get-ChildItem -LiteralPath $AgentCopy -Recurse -Include "__pycache__", "*.pyc", "queue.*", "sync_state.json", "dead_letter.json" -Force -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
& icacls $AppDir /inheritance:r /grant:r "SYSTEM:(OI)(CI)RX" "Administrators:(OI)(CI)F" | Out-Null

$TokenFile = Join-Path $DataDir "device_token.txt"
Set-Content -Path $TokenFile -Value $DeviceToken -NoNewline -Encoding ascii
& icacls $TokenFile /inheritance:r /grant:r "SYSTEM:F" "Administrators:F" | Out-Null

$CommKeyFile = Join-Path $DataDir "comm_key.txt"
Set-Content -Path $CommKeyFile -Value "$DeviceCommKey" -NoNewline -Encoding ascii
& icacls $CommKeyFile /inheritance:r /grant:r "SYSTEM:F" "Administrators:F" | Out-Null

# The agent enforces ZK_ALLOWED_PORTS (default 4370). A terminal on any other port must export that port or every cycle fails.
$AllowedPortsLine = ""
if ($DevicePort -ne 4370) {
  $AllowedPortsLine = "set ZK_ALLOWED_PORTS=$DevicePort"
}

$EnvWrapper = Join-Path $DataDir "run_agent.cmd"
@"
@echo off
set AGENT_DATA_DIR=$DataDir
set DEVICE_TOKEN_FILE=$TokenFile
set DEVICE_COMM_KEY_FILE=$CommKeyFile
set DEVICE_TIMEZONE=$DeviceTimezone
set DEVICE_TRANSPORT=$Transport
$AllowedPortsLine
cd /d "$AppDir"
"$PythonExe" -m sync_agent.agent --erp-url "$ErpUrl" --ip "$DeviceIp" --port $DevicePort --transport $Transport --once
"@ | Set-Content -Path $EnvWrapper -Encoding ascii
& icacls $EnvWrapper /inheritance:r /grant:r "SYSTEM:RX" "Administrators:F" | Out-Null

$TaskName = "StoryZenic-K40-SyncAgent"
$Action = New-ScheduledTaskAction -Execute $EnvWrapper -WorkingDirectory $AppDir

$Trigger = New-ScheduledTaskTrigger -AtStartup
$Trigger.Repetition = (New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration (New-TimeSpan -Days 3650)).Repetition

$Settings = New-ScheduledTaskSettingsSet `
  -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
  -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
  -ExecutionTimeLimit (New-TimeSpan -Minutes 4) `
  -MultipleInstances IgnoreNew

$Principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Principal $Principal -Force | Out-Null
Write-Host "[ok] Scheduled Task '$TaskName' installed (at startup + every 5 minutes as SYSTEM, code: $AppDir, data: $DataDir)."
Write-Host "     Dead-lettered punches (if any) are listed in $DataDir\dead_letter.json; replay with: python -m sync_agent.agent --replay-dead-letter (with AGENT_DATA_DIR=$DataDir)."
Write-Host "     A queue.json from an older agent (no queue.key and no queue.json.mac) is imported once. A quarantined queue is left beside it as queue.json.corrupt-* under $DataDir."
