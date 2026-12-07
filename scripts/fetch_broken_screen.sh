#!/bin/bash
# 屏坏/板板机行情采集：AI 算力用途（不挑屏幕电池，只认主板好坏）
set -u
cd /root/projects/goofish-scout
export XIANYU_DATA_DIR=/root/xianyu-data
PY=.venv/bin/python
KEYWORDS=(
  "小米14 屏坏"
  "小米15 屏坏"
  "iQOO 12 主板"
  "一加13 屏坏"
  "8Gen3 屏好"
  "8Gen3 主板"
  "安卓主板机 拆机"
  "旗舰 屏坏 主板完好"
)
for kw in "${KEYWORDS[@]}"; do
  echo "=== $kw $(date +%H:%M:%S)"
  $PY scripts/xianyu.py search "$kw" --pages 1 --quiet 2>&1 | tail -2
  sleep 12
done
echo "=== DONE"
