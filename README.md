# Discord Music Bot

Музичний бот для Discord: грає з YouTube, YouTube Music і SoundCloud (треки, плейлисти,
пошук за назвою). Посилання Spotify (трек, альбом, плейлист) теж приймає: Spotify звук
не віддає (DRM), тому бот бере назву й виконавця і знаходить пісню на YouTube.
Ключ Spotify API не потрібен; з плейлиста Spotify береться до ~100 перших треків.

## Як виглядає в чаті

- **Один пульт на сервер.** Повідомлення з обкладинкою, прогресом і кнопками
  оновлюється на місці, а не спамить новим повідомленням на кожен трек.
  Якщо пульт загубився вгорі чату, з наступним треком він сам переїжджає вниз
  (або одразу — командою `/nowplaying`).
- **Тихі відповіді.** Відповіді на `/skip`, `/volume` тощо бачить лише той, хто натиснув.
- «Додано в чергу» видно всім, але повідомлення зникає через 15 секунд.

Кнопки пульта: ⏮️ ⏯️ ⏭️ ⏹️ · 🔁 повтор · 🔀 перемішати · 🔉 🔊 гучність · 📜 черга.
Працюють і після перезапуску бота; керувати можуть лише ті, хто в голосовому каналі з ботом.

## Команди

| Команда | Що робить |
|---|---|
| `/play <назва або посилання>` | Грати або додати в чергу (YouTube, SoundCloud, Spotify; плейлисти теж) |
| `/pause` | Пауза / продовжити |
| `/skip`, `/previous` | Наступний / попередній трек |
| `/seek 1:30` | Перемотати |
| `/loop` | Повтор: вимкнено / трек / черга |
| `/volume 0–150` | Гучність (зберігається між треками) |
| `/queue` | Черга з гортанням сторінок |
| `/shuffle`, `/remove <№>`, `/clear` | Керування чергою |
| `/nowplaying` | Перенести пульт вниз чату |
| `/stop` | Зупинити й вийти з каналу |
| `/help` | Інструкція для користувачів (бачиш лише ти) |
| `/info` | Про бота: джерела музики, як працює, посилання на GitHub |

Бот сам виходить, якщо черга порожня 5 хвилин або в каналі нікого не лишилось 1 хвилину.

## Запуск локально

Потрібні Python 3.10+, FFmpeg і [Deno](https://deno.com) (його використовує yt-dlp для YouTube).

```bash
python -m venv venv
venv/bin/pip install -r requirements.txt   # Windows: venv\Scripts\pip
cp .env.example .env                       # і впиши DISCORD_TOKEN
venv/bin/python bot.py
```

## Сервер (Proxmox LXC, Debian 12)

Перше встановлення — від root у контейнері:

```bash
curl -fsSL https://raw.githubusercontent.com/0999271690alex/discord-music-bot/main/deploy/install.sh | bash
nano /opt/music-bot/.env        # DISCORD_TOKEN=...
systemctl start musicbot
journalctl -u musicbot -f       # логи
```

Оновлення після `git push`:

```bash
/opt/music-bot/deploy/update.sh
```

yt-dlp оновлюється автоматично щодня о 05:00 (YouTube часто ламає старі версії).

## Налаштування бота в Discord Developer Portal

1. https://discord.com/developers/applications → New Application → Bot → Reset Token.
2. Privileged intents **не потрібні**.
3. OAuth2 → URL Generator: scopes `bot`, `applications.commands`;
   права: View Channels, Send Messages, Embed Links, Read Message History, Connect, Speak.
