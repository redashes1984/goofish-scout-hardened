#!/usr/bin/env bash
export DISPLAY=:1 XIANYU_DATA_DIR=/root/xianyu-data PYTHONDONTWRITEBYTECODE=1
cd /root/projects/goofish-scout
for i in $(seq 1 60); do
  echo "=== attempt $i $(date +%H:%M:%S) ==="
  .venv/bin/python scripts/xianyu.py login --headed --state /root/xianyu-data/goofish.json && { echo "LOGIN_OK"; exit 0; }
  sleep 3
done
echo "LOGIN_GAVE_UP"
