#!/usr/bin/env bash
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  echo "[KEY MASTER] 初回セットアップ中..."
  python3 -m venv .venv && .venv/bin/pip install -U pip && .venv/bin/pip install -r requirements.txt
fi
exec .venv/bin/python keymaster.py serve "$@"
