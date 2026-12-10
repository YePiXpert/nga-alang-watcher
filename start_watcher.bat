@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动 NGA -阿狼- 高频监控脚本...
python watcher.py
pause
