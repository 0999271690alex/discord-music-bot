#!/usr/bin/env bash
# Перше встановлення на чистому Debian/Ubuntu (LXC). Запускати від root.
set -euo pipefail
REPO="${REPO:-https://github.com/0999271690alex/discord-music-bot.git}"
BRANCH="${BRANCH:-main}"
DIR=/opt/music-bot

apt-get update
apt-get install -y python3 python3-venv ffmpeg git curl unzip ca-certificates sudo

# Deno — JS-рушій, без якого свіжий yt-dlp не розшифровує YouTube
if ! command -v deno >/dev/null; then
  curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh -s -- -y
fi

id musicbot >/dev/null 2>&1 || useradd -r -m -d /var/lib/musicbot -s /usr/sbin/nologin musicbot
[ -d "$DIR/.git" ] || git clone -b "$BRANCH" "$REPO" "$DIR"
python3 -m venv "$DIR/venv"
"$DIR/venv/bin/pip" install -q --upgrade pip
"$DIR/venv/bin/pip" install -q -r "$DIR/requirements.txt"
[ -f "$DIR/.env" ] || cp "$DIR/.env.example" "$DIR/.env"
chmod 600 "$DIR/.env"
chown -R musicbot:musicbot "$DIR"

cp "$DIR/musicbot.service" /etc/systemd/system/musicbot.service
cp "$DIR/deploy/yt-dlp-update.service" "$DIR/deploy/yt-dlp-update.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now yt-dlp-update.timer
systemctl enable musicbot
echo "Готово. Впиши токен у $DIR/.env і запусти: systemctl start musicbot"
