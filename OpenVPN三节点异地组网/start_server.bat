@echo off
chcp 65001 >nul
net session >nul 2>&1
if %errorlevel% neq 0 (
  echo [*] Requesting administrator privileges...
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b
)
cd /d "%~dp0"
echo [*] Starting OpenVPN server 192.168.4.144:1194/udp ...
echo [*] Keep this window OPEN. Closing it stops the tunnel.
"E:\OpenVPN\bin\openvpn.exe" --config server.ovpn --log server.log
pause
