@echo off
chcp 65001 >nul
net session >nul 2>&1
if %errorlevel% neq 0 (
  echo [*] Requesting administrator privileges...
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b
)
echo [*] Enabling ICMP Echo Request inbound rules...
powershell -NoProfile -Command "Enable-NetFirewallRule -Name 'FPS-ICMP4-ERQ-In-V2'; Enable-NetFirewallRule -Name 'FPS-ICMP4-ERQ-In-NoScope'; Get-NetFirewallRule -Name 'FPS-ICMP4-ERQ-In-V2','FPS-ICMP4-ERQ-In-NoScope' | Select-Object Name,Enabled,Action | Format-Table -AutoSize"
echo.
echo [*] ICMP rules enabled. Now EC5500 should be able to ping 10.9.0.1.
echo [*] Keep OpenVPN server running.
pause
