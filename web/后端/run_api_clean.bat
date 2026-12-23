@echo off
REM Start local backend with a CLEAN data dir (no production state)
REM Use this when you want to test from scratch: add sows, cameras, accounts
cd /d %~dp0
if not exist data_clean mkdir data_clean
echo Starting CLEAN local pigapi on http://127.0.0.1:8092
echo Data dir: %~dp0data_clean
python pigapi.py --host 127.0.0.1 --port 8092 --data-dir data_clean --outputs-dir data\outputs
pause
