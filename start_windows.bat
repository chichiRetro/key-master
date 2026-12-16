@echo off
rem ソースから起動（Python 3.10 以上が必要）。配布版の KeyMaster.exe を使う場合は不要です。
chcp 65001 >nul
cd /d "%~dp0"
if not exist .venv (
  echo [KEY MASTER] 初回セットアップ中...
  py -3 -m venv .venv 2>nul || python -m venv .venv
  .venv\Scripts\python -m pip install -q -U pip
  .venv\Scripts\python -m pip install -q -r requirements.txt
)
.venv\Scripts\python keymaster.py serve %*
