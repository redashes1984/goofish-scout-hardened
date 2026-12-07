#!/usr/bin/env bash
export DISPLAY=:1 XIANYU_DATA_DIR=/root/xianyu-data PYTHONDONTWRITEBYTECODE=1
cd /root/projects/goofish-scout
for i in $(seq 1 30); do
  echo "=== attempt $i $(date +%H:%M:%S) ==="
  .venv/bin/python -c "
import sys; sys.path.insert(0, 'scripts')
from pathlib import Path
import login
p = login.login_with_browser(Path('/root/xianyu-data/goofish.json'), timeout_s=300, channel=None, quiet=False)
print('LOGIN_OK', p)
" && { echo "DONE"; exit 0; }
  sleep 2
done
echo "LOGIN_GAVE_UP"
exit 1
