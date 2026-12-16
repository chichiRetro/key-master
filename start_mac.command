#!/usr/bin/env bash
# ソースから起動（Python 3.10 以上が必要）。配布版の KeyMaster.app を使う場合は不要です。
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  echo "[KEY MASTER] 初回セットアップ中..."
  python3 -m venv .venv && .venv/bin/pip install -q -U pip && .venv/bin/pip install -q -r requirements.txt
fi
exec .venv/bin/python keymaster.py serve "$@"
