#Requires -RunAsAdministrator
<#
  Video wall installer. Run once (and again for updates) in an elevated PowerShell,
  while logged in as the account that will run the wall.
#>
param(
    [int]$Port = 8080,
    [string]$Base = "C:\signage"
)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$User = "$env:USERDOMAIN\$env:USERNAME"

function Check($what) { if ($LASTEXITCODE -ne 0) { throw "$what failed (exit $LASTEXITCODE)" } }
function Set-Reg($path, $name, $value, $type = "DWord") {
    if (-not (Test-Path $path)) { New-Item -Path $path -Force | Out-Null }
    Set-ItemProperty -Path $path -Name $name -Value $value -Type $type
}

Write-Host "==> Installing for user $User"
if (-not (Test-Path .\signage.py)) { throw "signage.py not found next to setup.ps1" }

Write-Host "==> Stopping running instance (if any)"
if (Get-ScheduledTask -TaskName SignageWall -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName SignageWall -ErrorAction SilentlyContinue
}
Get-Process pythonw, mpv -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep -Seconds 1

Write-Host "==> Folders"
"app","media","tmp","logs","bin","mpv" | ForEach-Object {
    New-Item -ItemType Directory -Force -Path (Join-Path $Base $_) | Out-Null }
# Wall user may write in the whole tree (media, logs, maintenance flag); config.json is locked down below
icacls $Base /grant "${User}:(OI)(CI)M" | Out-Null
Copy-Item .\signage.py "$Base\app\signage.py" -Force

Write-Host "==> Checking mpv / ffprobe"
$Mpv = "$Base\mpv\mpv.exe"
if (-not (Test-Path $Mpv)) { throw "mpv.exe not found at $Mpv. Download and extract it first." }
$FFprobe = if (Test-Path "$Base\bin\ffprobe.exe") { "$Base\bin\ffprobe.exe" }
           else { (Get-Command ffprobe -ErrorAction SilentlyContinue).Source }
if (-not $FFprobe) { throw "ffprobe not found. Install Gyan.FFmpeg (and reopen PowerShell) or copy ffprobe.exe to $Base\bin" }

Write-Host "==> Python venv"
if (Get-Command py -ErrorAction SilentlyContinue) { py -3 -m venv "$Base\venv" } else { python -m venv "$Base\venv" }
Check "venv"
$VPy = "$Base\venv\Scripts\python.exe"
& $VPy -m pip install --upgrade pip;                        Check "pip upgrade"
& $VPy -m pip install fastapi uvicorn python-multipart;     Check "pip install"

Write-Host "==> Config"
$CfgPath = "$Base\config.json"
if (-not (Test-Path $CfgPath)) {
    [ordered]@{
        port = $Port; mpv = $Mpv; ffprobe = $FFprobe
        wall = "auto"; test_mode = $false
        video_width = 1920; video_height = 3240
        keep = 3; strict_resolution = $false; session_hours = 12
    } | ConvertTo-Json | Set-Content -Path $CfgPath -Encoding UTF8
    icacls $CfgPath /inheritance:r /grant:r "${User}:(R)" "Administrators:(F)" "SYSTEM:(F)" | Out-Null
}
if (-not (Get-Content $CfgPath -Raw | ConvertFrom-Json).password_hash) {
    Write-Host "==> Choose the web UI password"
    & $VPy "$Base\app\signage.py" --set-password; Check "set password"
}

Write-Host "==> Power: never sleep, never turn off displays"
foreach ($s in "monitor-timeout","standby-timeout","hibernate-timeout","disk-timeout") {
    powercfg /change "$s-ac" 0; powercfg /change "$s-dc" 0 }
powercfg /hibernate off

Write-Host "==> Screensaver, notifications, nag screens off (current user)"
Set-Reg "HKCU:\Control Panel\Desktop" ScreenSaveActive "0" String
Set-Reg "HKCU:\Software\Microsoft\Windows\CurrentVersion\PushNotifications" ToastEnabled 0
Set-Reg "HKCU:\Software\Microsoft\Windows\CurrentVersion\ContentDeliveryManager" "SubscribedContent-310093Enabled" 0
Set-Reg "HKCU:\Software\Microsoft\Windows\CurrentVersion\UserProfileEngagement" ScoobeSystemSettingEnabled 0

Write-Host "==> Windows Update: no automatic reboot while logged on"
Set-Reg "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU" NoAutoRebootWithLoggedOnUsers 1

Write-Host "==> Firewall (Private/Domain networks only)"
Get-NetFirewallRule -DisplayName "Signage*" -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -DisplayName "Signage API (TCP $Port)" -Direction Inbound -Protocol TCP `
    -LocalPort $Port -Action Allow -Profile Private,Domain | Out-Null
$PyDir = & $VPy -c "import sys,os;print(os.path.dirname(sys._base_executable))"
foreach ($exe in "python.exe","pythonw.exe") {
    New-NetFirewallRule -DisplayName "Signage $exe" -Direction Inbound -Program (Join-Path $PyDir $exe) `
        -Protocol TCP -LocalPort $Port -Action Allow -Profile Private,Domain | Out-Null }

Write-Host "==> Scheduled task (at logon + relaunch check every minute)"
$action  = New-ScheduledTaskAction -Execute "$Base\venv\Scripts\pythonw.exe" `
           -Argument "`"$Base\app\signage.py`"" -WorkingDirectory "$Base\app"
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $User
$trigger.Delay = "PT10S"
$trigger.Repetition = (New-ScheduledTaskTrigger -Once -At (Get-Date) `
                       -RepetitionInterval (New-TimeSpan -Minutes 1)).Repetition
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
            -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable
$principal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName "SignageWall" -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal -Force | Out-Null

$ips = (Get-NetIPAddress -AddressFamily IPv4 | Where-Object {
    $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*" }).IPAddress
Write-Host ""
Write-Host "Done."
foreach ($ip in $ips) { Write-Host "  Web UI    : http://${ip}:$Port/" }
Write-Host "  Start now : Start-ScheduledTask -TaskName SignageWall   (or reboot)"
if (Test-Path "$Base\maintenance.flag") {
    Write-Host "  NOTE      : maintenance mode is ON. Resume playback in the web UI." -ForegroundColor Yellow
}