@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist .venv (
  echo [KEY MASTER] 初回セットアップ中...
  py -3 -m venv .venv 2>nul || python -m venv .venv
  .venv\Scripts\python -m pip install -U pip
  .venv\Scripts\python -m pip install -r requirements.txt
)
.venv\Scripts\python keymaster.py serve %*
pause
