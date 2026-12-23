@echo off
REM Local test backend (mirror of edge server pigapi.py)
REM Port 8091 avoids 8081 / 8090 / 8082 used elsewhere
cd /d %~dp0
echo Starting local pigapi on http://127.0.0.1:8081
echo Data dir: %~dp0data
python pigapi.py --host 127.0.0.1 --port 8081 --data-dir data --outputs-dir data\outputs
pause
