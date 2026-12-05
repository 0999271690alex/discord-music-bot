#!/usr/bin/env bash
# Підтягнути свіжий код з GitHub і перезапустити бота.
set -euo pipefail
cd /opt/music-bot
sudo -u musicbot git pull --ff-only
sudo -u musicbot venv/bin/pip install -q -U -r requirements.txt
systemctl restart musicbot
systemctl --no-pager --lines=5 status musicbot
