"""Discord music bot (v2).

Один «пульт» на сервер: повідомлення з треком, прогресом і кнопками,
яке редагується на місці замість того, щоб засмічувати чат.
Відповіді на команди керування — приховані (ephemeral).
"""

import asyncio
import json
import logging
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from collections import deque
from dataclasses import dataclass

import discord
import yt_dlp
from discord import app_commands
from discord.ext import commands

log = logging.getLogger("musicbot")


# ─── Налаштування ────────────────────────────────────────────────────────────

def _load_env(path: str) -> None:
    """Мінімальний читач .env (без зовнішніх залежностей)."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

TOKEN = os.getenv("DISCORD_TOKEN")
DEFAULT_VOLUME = int(os.getenv("DEFAULT_VOLUME", "50"))      # %
IDLE_TIMEOUT = int(os.getenv("IDLE_TIMEOUT", "300"))         # с без треків → вихід
ALONE_TIMEOUT = int(os.getenv("ALONE_TIMEOUT", "60"))        # с сам у каналі → вихід
PLAYLIST_LIMIT = int(os.getenv("PLAYLIST_LIMIT", "200"))
OPUS_BITRATE = int(os.getenv("OPUS_BITRATE", "192"))            # кбіт/с, що бот шле в Discord
PROGRESS_INTERVAL = max(2, int(os.getenv("PROGRESS_INTERVAL", "2")))  # с між оновленнями пульта (Discord не дає частіше)
NOTICE_TTL = 15                                              # с життя «Додано…»
REPO_URL = os.getenv("REPO_URL", "https://github.com/0999271690alex/discord-music-bot")
BOT_STARTED = time.time()
# Канал музики (назва): команди працюють лише там, і там же живе пульт. Порожньо — будь-де.
MUSIC_CHANNEL = os.getenv("MUSIC_CHANNEL", "music").strip().lstrip("#")
ANYWHERE = {"help", "info"}                                   # ці команди — у будь-якому каналі
PLAYS_DB = os.getenv("PLAYS_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "plays.db"))

ACCENT = 0xFF4D6D
MUTED = 0x2B2D31
BAR_LEN = 30

YTDL_BASE = {
    "format": "bestaudio/best",
    "quiet": True,
    "no_warnings": True,
    "ignoreerrors": True,
    "default_search": "ytsearch",
    "source_address": "0.0.0.0",
    "playlistend": PLAYLIST_LIMIT,
}
FFMPEG_OPTIONS = "-vn -loglevel error"

LOOP_OFF, LOOP_TRACK, LOOP_QUEUE = range(3)
LOOP_EMOJI = {LOOP_OFF: "🔁", LOOP_TRACK: "🔂", LOOP_QUEUE: "🔁"}
LOOP_LABEL = {LOOP_OFF: "вимк.", LOOP_TRACK: "трек", LOOP_QUEUE: "черга"}


# ─── Утиліти ────────────────────────────────────────────────────────────────

def fmt_time(seconds: float) -> str:
    seconds = max(0, int(seconds))
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def parse_time(text: str) -> int | None:
    """'90', '1:30', '1:02:03' → секунди."""
    try:
        parts = [int(p) for p in text.strip().split(":")]
    except ValueError:
        return None
    if not parts or len(parts) > 3 or any(p < 0 for p in parts):
        return None
    total = 0
    for p in parts:
        total = total * 60 + p
    return total


def clean(text: str, limit: int = 60) -> str:
    text = text.replace("[", "(").replace("]", ")").replace("*", "").replace("`", "'")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def progress_bar(elapsed: float, total: int) -> str:
    if not total:
        return f"`{fmt_time(elapsed)}` 🔴 наживо"
    ratio = min(max(elapsed / total, 0), 1)
    pos = min(int(ratio * BAR_LEN), BAR_LEN - 1)
    bar = "━" * pos + "●" + "─" * (BAR_LEN - pos - 1)
    return f"`{fmt_time(elapsed)}` {bar} `{fmt_time(total)}`"


def ytdl(**extra) -> yt_dlp.YoutubeDL:
    # Новий екземпляр на кожен виклик: YoutubeDL не потокобезпечний.
    return yt_dlp.YoutubeDL({**YTDL_BASE, **extra})


# ─── Історія відтворень ─────────────────────────────────────────────────────
# Що грало й хто ставив; цю базу (лише читання) бере бот-монітор для /music і ролі «Діджей з району».

class PlaysLog:
    def __init__(self, path: str):
        self.db: sqlite3.Connection | None = None
        try:
            os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
            os.umask(0o022)  # монітор (інший користувач) має читати файл
            self.db = sqlite3.connect(path, isolation_level=None)
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS plays (id INTEGER PRIMARY KEY, guild_id INTEGER, user_id INTEGER,"
                " title TEXT, url TEXT, uploader TEXT, duration INTEGER, started REAL,"
                " played INTEGER DEFAULT 0, skipped INTEGER DEFAULT 0)"
            )
            self.db.execute("CREATE INDEX IF NOT EXISTS plays_g ON plays(guild_id, started)")
        except Exception:  # noqa: BLE001 — статистика не повинна ламати музику
            log.exception("plays db unavailable: %s", path)
            self.db = None

    def start(self, guild_id: int, t: "Track") -> int | None:
        if not self.db:
            return None
        try:
            return self.db.execute(
                "INSERT INTO plays (guild_id, user_id, title, url, uploader, duration, started)"
                " VALUES (?,?,?,?,?,?,?)",
                (guild_id, t.requester_id, t.title, t.url, t.uploader, t.duration, int(time.time())),
            ).lastrowid
        except Exception:  # noqa: BLE001
            log.exception("plays insert failed")
            return None

    def finish(self, play_id: int | None, played: float, skipped: bool) -> None:
        if not self.db or not play_id:
            return
        try:
            self.db.execute("UPDATE plays SET played=?, skipped=? WHERE id=?",
                            (int(max(played, 0)), int(skipped), play_id))
        except Exception:  # noqa: BLE001
            log.exception("plays update failed")


PLAYS = PlaysLog(PLAYS_DB)


# ─── Треки ──────────────────────────────────────────────────────────────────

@dataclass
class Track:
    title: str
    url: str
    duration: int = 0
    thumbnail: str = ""
    uploader: str = ""
    requester_id: int = 0
    query: str = ""   # для Spotify: що шукати на YouTube; порожньо = вже знайдено

    @classmethod
    def from_info(cls, d: dict, requester_id: int) -> "Track":
        url = d.get("webpage_url") or ""
        if not url:
            raw = d.get("url") or ""
            if raw.startswith("http") and "googlevideo" not in raw:
                url = raw
            elif d.get("id"):
                url = f"https://www.youtube.com/watch?v={d['id']}"
            else:
                url = raw
        if d.get("id") and "youtu" in url:
            # Найбільша 16:9-обкладинка зі списку (hq720 тощо); hqdefault 4:3 має «вшиті» чорні смуги.
            wide = [
                t for t in d.get("thumbnails") or []
                if t.get("width") and t.get("height") and t["width"] / t["height"] > 1.7
            ]
            thumb = (
                max(wide, key=lambda t: t["width"])["url"]
                if wide else f"https://i.ytimg.com/vi/{d['id']}/mqdefault.jpg"
            )
        else:
            thumb = d.get("thumbnail") or ""
            if not thumb and d.get("thumbnails"):
                thumb = d["thumbnails"][-1].get("url", "")
        return cls(
            title=d.get("title") or "Без назви",
            url=url,
            duration=int(d.get("duration") or 0),
            thumbnail=thumb,
            uploader=d.get("uploader") or d.get("channel") or "",
            requester_id=requester_id,
        )

    @property
    def link(self) -> str:
        return f"[{clean(self.title)}]({self.url})"


SPOTIFY_RE = re.compile(
    r"(?:open\.spotify\.com/(?:intl-[\w-]+/)?(?:embed/)?|spotify:)(track|album|playlist)[/:]([A-Za-z0-9]{22})"
)


def _http_get(url: str) -> tuple[str, str]:
    """GET → (кінцева адреса після редиректів, текст)."""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.geturl(), resp.read().decode("utf-8", "replace")


def spotify_tracks(query: str, requester_id: int) -> list[Track] | None:
    """Spotify-посилання → треки з назвою й виконавцем (звук потім шукаємо на YouTube).

    Звук зі Spotify брати не можна (DRM), а назви віддає публічна embed-сторінка,
    тож ключ API не потрібен. None — це не Spotify-посилання.
    """
    if "spotify.link/" in query or "spotify.app.link/" in query:
        query = _http_get(query)[0]  # коротке посилання з телефона → повне
    m = SPOTIFY_RE.search(query)
    if not m:
        return None
    kind, sid = m.groups()
    html = _http_get(f"https://open.spotify.com/embed/{kind}/{sid}")[1]
    data = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, re.S)
    if not data:
        raise RuntimeError("Spotify: не знайшов даних на сторінці")
    entity = json.loads(data.group(1))["props"]["pageProps"]["state"]["data"]["entity"]

    if kind == "track":
        items = [{
            "uri": entity.get("uri", ""),
            "title": entity.get("name") or entity.get("title") or "",
            "subtitle": ", ".join(a["name"] for a in entity.get("artists") or []),
            "duration": entity.get("duration") or 0,
        }]
    else:
        items = entity.get("trackList") or []

    tracks = []
    for it in items[:PLAYLIST_LIMIT]:
        title = (it.get("title") or "").strip()
        if not title:
            continue
        artist = (it.get("subtitle") or "").replace("\xa0", " ").strip()
        tid = (it.get("uri") or "").rsplit(":", 1)[-1]
        tracks.append(Track(
            title=f"{artist.split(',')[0]} — {title}" if artist else title,
            url=f"https://open.spotify.com/track/{tid}" if tid else query,
            duration=int((it.get("duration") or 0) / 1000),
            uploader=artist,
            requester_id=requester_id,
            query=f"{artist} - {title}" if artist else title,
        ))
    return tracks


def resolve_on_youtube(track: Track) -> bool:
    """Блокуюче: знайти Spotify-трек на YouTube і підставити його адресу."""
    if not track.query:
        return True
    info = ytdl(extract_flat=True).extract_info(f"ytsearch1:{track.query}", download=False)
    entries = [e for e in (info or {}).get("entries") or [] if e]
    if not entries:
        return False
    found = Track.from_info(entries[0], track.requester_id)
    track.url, track.thumbnail, track.query = found.url, found.thumbnail, ""
    track.duration = track.duration or found.duration
    return True


async def search_tracks(query: str, requester_id: int) -> list[Track]:
    spotify = await asyncio.to_thread(spotify_tracks, query, requester_id)
    if spotify is not None:
        if len(spotify) == 1:
            # один трек — шукаємо одразу, щоб відповідь і обкладинка були правильні
            if not await asyncio.to_thread(resolve_on_youtube, spotify[0]):
                return []
        return spotify

    def run():
        if query.startswith(("http://", "https://")):
            return ytdl(extract_flat="in_playlist").extract_info(query, download=False)
        return ytdl(extract_flat=True).extract_info(f"ytsearch1:{query}", download=False)

    data = await asyncio.to_thread(run)
    if not data:
        return []
    entries = data.get("entries") if "entries" in data else [data]
    return [
        Track.from_info(e, requester_id)
        for e in entries
        if e and (e.get("url") or e.get("webpage_url") or e.get("id"))
    ]


YTDLP_BIN = os.path.join(os.path.dirname(sys.executable), "yt-dlp")
if not os.path.exists(YTDLP_BIN):
    YTDLP_BIN = shutil.which("yt-dlp") or "yt-dlp"


class YtdlpSource(discord.FFmpegPCMAudio):
    """yt-dlp качає аудіо в stdout → ffmpeg декодує з pipe.

    Пряме googlevideo-посилання у ffmpeg YouTube відхиляє (403),
    а сам yt-dlp завантажує частинами й проходить.
    """

    def __init__(self, url: str, seek: int = 0):
        self.downloader = subprocess.Popen(
            [YTDLP_BIN, "-q", "--no-warnings", "--no-playlist", "-f", "bestaudio[acodec=opus]/bestaudio/best", "-o", "-", url],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        options = (f"-ss {seek} " if seek else "") + FFMPEG_OPTIONS
        self._buffer: deque[bytes] = deque()
        super().__init__(self.downloader.stdout, pipe=True, before_options="-nostdin", options=options)

    def prime(self, frames: int = 25) -> bool:
        """Блокуюче: набрати ~0.5 с аудіо ДО старту відтворення.

        Інакше discord.py починає відлік одразу, перші секунди yt-dlp ще вантажить,
        а потім плеєр «наздоганяє» пачкою пакетів, які Discord відкидає — і початок треку губиться.
        """
        for _ in range(frames):
            frame = super().read()
            if not frame:
                break
            self._buffer.append(frame)
        return bool(self._buffer)

    def read(self) -> bytes:
        if self._buffer:
            return self._buffer.popleft()
        return super().read()

    def cleanup(self) -> None:
        super().cleanup()
        code = self.downloader.poll()
        if code is None:
            self.downloader.kill()
        elif code > 0:  # від'ємний код = ми самі вбили процес (skip/stop)
            err = (self.downloader.stderr.read() or b"").decode(errors="ignore").strip()
            log.warning("yt-dlp failed (%s): %s", code, err[-300:])
        try:
            self.downloader.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


# ─── Плеєр одного сервера ───────────────────────────────────────────────────

class GuildPlayer:
    def __init__(self, bot: commands.Bot, guild: discord.Guild):
        self.bot = bot
        self.guild = guild
        self.queue: deque[Track] = deque()
        self.history: deque[Track] = deque(maxlen=50)
        self.current: Track | None = None
        self.text_channel: discord.abc.Messageable | None = None
        self.panel: discord.Message | None = None
        self.volume = DEFAULT_VOLUME / 100
        self.loop = LOOP_OFF

        self._next = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._progress_task: asyncio.Task | None = None
        self._alone_task: asyncio.Task | None = None
        self._panel_lock = asyncio.Lock()

        self._started = 0.0
        self._offset = 0.0
        self._paused_at = 0.0
        self._paused_total = 0.0

        self.loading = False
        self._seek_to: int | None = None
        self._skipped = False
        self._went_back = False
        self._play_id: int | None = None

    # — стан —

    @property
    def vc(self) -> discord.VoiceClient | None:
        return self.guild.voice_client  # type: ignore[return-value]

    @property
    def paused(self) -> bool:
        return bool(self.vc and self.vc.is_paused())

    def elapsed(self) -> float:
        if not self._started:
            return self._offset
        now = self._paused_at or time.monotonic()
        return self._offset + now - self._started - self._paused_total

    def queue_duration(self) -> int:
        return sum(t.duration for t in self.queue)

    # — керування —

    def start(self) -> None:
        if not self._task or self._task.done():
            self._task = asyncio.create_task(self._run())

    def pause(self) -> bool:
        if self.vc and self.vc.is_playing():
            self.vc.pause()
            self._paused_at = time.monotonic()
            return True
        return False

    def resume(self) -> bool:
        if self.vc and self.vc.is_paused():
            self.vc.resume()
            self._paused_total += time.monotonic() - self._paused_at
            self._paused_at = 0.0
            return True
        return False

    def skip(self) -> bool:
        if self.vc and (self.vc.is_playing() or self.vc.is_paused()):
            self._skipped = True
            self.vc.stop()
            return True
        return False

    def previous(self) -> bool:
        if not self.history or not self.vc:
            return False
        prev = self.history.pop()
        if self.current:
            self.queue.appendleft(self.current)
        self.queue.appendleft(prev)
        self._went_back = True
        self.vc.stop()
        return True

    def seek(self, seconds: int) -> bool:
        if not self.current or not self.vc:
            return False
        if self.current.duration:
            seconds = min(seconds, max(self.current.duration - 1, 0))
        self._seek_to = seconds
        self.vc.stop()
        return True

    def set_volume(self, value: float) -> None:
        self.volume = min(max(value, 0.0), 1.5)
        if self.vc and isinstance(self.vc.source, discord.PCMVolumeTransformer):
            self.vc.source.volume = self.volume

    def cycle_loop(self) -> int:
        self.loop = (self.loop + 1) % 3
        return self.loop

    def shuffle(self) -> None:
        items = list(self.queue)
        random.shuffle(items)
        self.queue = deque(items)

    # — головний цикл —

    async def _run(self) -> None:
        try:
            while True:
                self._next.clear()
                seek, self._seek_to = self._seek_to, None

                if seek is None:
                    if not self.queue:
                        if not await self._wait_for_tracks():
                            return
                        continue
                    self.current = self.queue.popleft()

                track = self.current
                assert track is not None
                vc = self.vc
                if not vc or not vc.is_connected():
                    return

                if track.query:  # Spotify-трек, який ще не знайшли на YouTube
                    try:
                        found = await asyncio.to_thread(resolve_on_youtube, track)
                    except Exception as e:  # noqa: BLE001
                        log.warning("youtube lookup failed for %r: %s", track.query, e)
                        found = False
                    if not found:
                        await self._notice(f"⚠️ Не знайшов на YouTube **{clean(track.title)}** — пропускаю.")
                        self._finish_track(track, failed=True)
                        continue

                raw = YtdlpSource(track.url, seek or 0)
                self.loading = True
                self._started = 0.0
                self._offset = float(seek or 0)
                if seek is None:
                    await self.update_panel(new_track=True)
                try:
                    ready = await asyncio.to_thread(raw.prime)
                except asyncio.CancelledError:
                    raw.cleanup()
                    raise
                finally:
                    self.loading = False
                vc = self.vc
                if not ready or not vc or not vc.is_connected():
                    raw.cleanup()
                    if not vc or not vc.is_connected():
                        return
                    await self._notice(f"⚠️ Не вдалося відтворити **{clean(track.title)}** — пропускаю.")
                    self._finish_track(track, failed=True)
                    continue
                source = discord.PCMVolumeTransformer(raw, volume=self.volume)
                self._started = time.monotonic()
                self._offset = float(seek or 0)
                self._paused_at = self._paused_total = 0.0
                vc.play(
                    source, after=self._after, bitrate=OPUS_BITRATE,
                    signal_type="music", expected_packet_loss=0.02,
                )
                if seek is None:
                    self._play_id = PLAYS.start(self.guild.id, track)

                await self.update_panel()
                self._ensure_progress()
                self._prefetch_next()
                await self._next.wait()

                if self._seek_to is not None:
                    continue  # той самий трек з нової позиції
                failed = (
                    time.monotonic() - self._started < 3
                    and not self._skipped and not self._went_back and self.vc
                )
                if failed:
                    await self._notice(f"⚠️ Не вдалося відтворити **{clean(track.title)}** — пропускаю.")
                    self._skipped = True  # щоб «повтор треку» не зациклився на битому треку
                PLAYS.finish(self._play_id, self.elapsed(), self._skipped and not failed)
                self._play_id = None
                self._finish_track(track)
        except asyncio.CancelledError:
            PLAYS.finish(self._play_id, self.elapsed(), True)  # /stop або вихід посеред треку
            self._play_id = None
            raise
        except Exception:  # noqa: BLE001
            log.exception("player loop crashed in guild %s", self.guild.id)
            await self.destroy("⚠️ Внутрішня помилка плеєра — відключаюсь.")

    def _after(self, error: Exception | None) -> None:
        if error:
            log.warning("playback error: %s", error)
        self.bot.loop.call_soon_threadsafe(self._next.set)

    def _finish_track(self, track: Track, failed: bool = False) -> None:
        if failed:
            self._skipped = True  # «повтор треку» не має зациклитись на битому треку
        if self._went_back:
            pass  # черга вже переставлена в previous()
        else:
            self.history.append(track)
            if self.loop == LOOP_TRACK and not self._skipped:
                self.queue.appendleft(track)
            elif self.loop == LOOP_QUEUE:
                self.queue.append(track)
        self._skipped = self._went_back = False
        self.current = None
        self._started = 0.0

    async def _wait_for_tracks(self) -> bool:
        self.current = None
        self._started = 0.0
        await self.update_panel()
        deadline = time.monotonic() + IDLE_TIMEOUT
        while time.monotonic() < deadline:
            if self.queue:
                return True
            if not self.vc or not self.vc.is_connected():
                await self.destroy(None)
                return False
            await asyncio.sleep(1)
        await self.destroy("💤 Черга порожня — відключаюсь.")
        return False

    # — пульт —

    def status_line(self) -> str:
        return f"🔊 {round(self.volume * 100)}%  ·  {LOOP_EMOJI[self.loop]} повтор: {LOOP_LABEL[self.loop]}"

    async def update_panel(self, new_track: bool = False) -> None:
        if not self.text_channel:
            return
        async with self._panel_lock:
            view = PanelLayout(self)
            if self.panel and new_track and not await self._panel_is_recent():
                # пульт загубився вгорі чату — переносимо його вниз
                await self._drop_panel()
            if self.panel:
                try:
                    await self.panel.edit(view=view, allowed_mentions=NO_PINGS)
                    return
                except discord.NotFound:
                    self.panel = None
                except discord.HTTPException as e:
                    # напр. старий пульт-ембед не можна перетворити — шлемо новий
                    log.info("panel edit failed (%s), reposting", e)
                    await self._drop_panel()
            try:
                self.panel = await self.text_channel.send(view=view, allowed_mentions=NO_PINGS)
            except discord.HTTPException as e:
                log.warning("cannot send panel: %s", e)
                return
            await self._delete_stale_panels()

    async def _delete_stale_panels(self) -> None:
        """Прибрати старі пульти бота (з минулих сесій/перезапусків) у цьому каналі."""
        try:
            async for m in self.text_channel.history(limit=50):  # type: ignore[union-attr]
                if m.author.id == self.bot.user.id and m.components and self.panel and m.id != self.panel.id:
                    await m.delete()
        except discord.HTTPException:
            pass

    async def _drop_panel(self) -> None:
        if self.panel:
            try:
                await self.panel.delete()
            except discord.HTTPException:
                pass
            self.panel = None

    async def repost_panel(self) -> None:
        await self._drop_panel()
        await self.update_panel()

    async def _panel_is_recent(self) -> bool:
        try:
            ids = [m.id async for m in self.text_channel.history(limit=5)]  # type: ignore[union-attr]
        except discord.HTTPException:
            return True
        return self.panel is not None and self.panel.id in ids

    def _prefetch_next(self) -> None:
        """Поки грає трек, заздалегідь знайти наступний Spotify-трек на YouTube."""
        if not self.queue or not self.queue[0].query:
            return
        nxt = self.queue[0]

        async def go():
            try:
                await asyncio.to_thread(resolve_on_youtube, nxt)
            except Exception as e:  # noqa: BLE001
                log.debug("prefetch failed for %r: %s", nxt.query, e)

        self._prefetch_task = asyncio.create_task(go())  # тримаємо посилання, щоб GC не прибив

    def _ensure_progress(self) -> None:
        if self._progress_task and not self._progress_task.done():
            return
        self._progress_task = asyncio.create_task(self._progress_loop())

    async def _progress_loop(self) -> None:
        while self.current and self.vc:
            await asyncio.sleep(PROGRESS_INTERVAL)
            if self.vc and self.vc.is_playing():
                await self.update_panel()

    async def _notice(self, text: str) -> None:
        if self.text_channel:
            try:
                await self.text_channel.send(text, delete_after=NOTICE_TTL)
            except discord.HTTPException:
                pass

    # — сам у каналі —

    def check_alone(self) -> None:
        vc = self.vc
        alone = bool(vc and vc.channel and not any(not m.bot for m in vc.channel.members))
        if alone and (not self._alone_task or self._alone_task.done()):
            self._alone_task = asyncio.create_task(self._leave_if_alone())
        elif not alone and self._alone_task and not self._alone_task.done():
            self._alone_task.cancel()

    async def _leave_if_alone(self) -> None:
        await asyncio.sleep(ALONE_TIMEOUT)
        vc = self.vc
        if vc and vc.channel and not any(not m.bot for m in vc.channel.members):
            await self.destroy("👋 Усі пішли з каналу — відключаюсь.")

    # — завершення —

    async def destroy(self, reason: str | None) -> None:
        if players.get(self.guild.id) is self:
            players.pop(self.guild.id, None)
        self.queue.clear()
        self.current = None
        for task in (self._task, self._progress_task, self._alone_task):
            if task and not task.done() and task is not asyncio.current_task():
                task.cancel()
        vc = self.vc
        if vc:
            vc.stop()
            await vc.disconnect(force=True)
        if self.panel:
            try:
                await self.panel.edit(
                    view=PanelLayout(final_text=reason or "⏹ Відтворення зупинено."),
                    allowed_mentions=NO_PINGS,
                )
            except discord.HTTPException:
                pass
            self.panel = None


players: dict[int, GuildPlayer] = {}


def get_player(guild: discord.Guild) -> GuildPlayer:
    player = players.get(guild.id)
    if player is None:
        player = players[guild.id] = GuildPlayer(bot, guild)
    return player


# ─── Кнопки пульта ──────────────────────────────────────────────────────────

GREY = discord.ButtonStyle.secondary


NO_PINGS = discord.AllowedMentions.none()


async def _redraw(interaction: discord.Interaction) -> None:
    player = get_player(interaction.guild)
    if interaction.message and player.panel and interaction.message.id == player.panel.id:
        await interaction.response.edit_message(view=PanelLayout(player), allowed_mentions=NO_PINGS)
    else:
        await interaction.response.defer()
        await player.update_panel()


async def on_prev(interaction: discord.Interaction) -> None:
    if not get_player(interaction.guild).previous():
        await interaction.response.send_message("Немає попереднього треку.", ephemeral=True)
        return
    await interaction.response.defer()


async def on_toggle(interaction: discord.Interaction) -> None:
    player = get_player(interaction.guild)
    player.resume() if player.paused else player.pause()
    await _redraw(interaction)


async def on_skip(interaction: discord.Interaction) -> None:
    get_player(interaction.guild).skip()
    await interaction.response.defer()


async def on_stop(interaction: discord.Interaction) -> None:
    await interaction.response.defer()
    await get_player(interaction.guild).destroy(f"⏹ Зупинив {interaction.user.mention}")


async def on_loop(interaction: discord.Interaction) -> None:
    get_player(interaction.guild).cycle_loop()
    await _redraw(interaction)


async def on_shuffle(interaction: discord.Interaction) -> None:
    player = get_player(interaction.guild)
    if len(player.queue) < 2:
        await interaction.response.send_message("Нема чого перемішувати.", ephemeral=True)
        return
    player.shuffle()
    await _redraw(interaction)


async def on_vol_down(interaction: discord.Interaction) -> None:
    player = get_player(interaction.guild)
    player.set_volume(round(player.volume - 0.1, 2))
    await _redraw(interaction)


async def on_vol_up(interaction: discord.Interaction) -> None:
    player = get_player(interaction.guild)
    player.set_volume(round(player.volume + 0.1, 2))
    await _redraw(interaction)


async def on_queue(interaction: discord.Interaction) -> None:
    view = QueueView(get_player(interaction.guild))
    await interaction.response.send_message(embed=view.build_embed(), view=view, ephemeral=True)


def _button(emoji: str, custom_id: str, handler, *, label: str | None = None,
            style=GREY, disabled: bool = False) -> discord.ui.Button:
    button = discord.ui.Button(emoji=emoji, label=label, style=style, custom_id=custom_id, disabled=disabled)

    async def callback(interaction: discord.Interaction) -> None:
        await handler(interaction)

    button.callback = callback
    return button


class PanelLayout(discord.ui.LayoutView):
    """Пульт на Components V2: обкладинка, текст і кнопки в одному блоці.

    Кнопки мають сталі custom_id, тому працюють і після перезапуску бота.
    """

    def __init__(self, player: GuildPlayer | None = None, *, final_text: str | None = None):
        super().__init__(timeout=None)
        if final_text is not None:
            self.add_item(discord.ui.Container(discord.ui.TextDisplay(final_text), accent_color=MUTED))
            return

        t = player.current if player else None
        paused = bool(player and player.paused)
        children: list[discord.ui.Item] = []

        if t is not None:
            if t.thumbnail:
                children.append(discord.ui.MediaGallery(discord.MediaGalleryItem(t.thumbnail)))
            head = "-# ⏳  ЗАВАНТАЖУЮ…" if player.loading else ("-# ⏸  НА ПАУЗІ" if paused else "-# 🎶  ЗАРАЗ ГРАЄ")
            sub = " · ".join(x for x in (clean(t.uploader, 40), fmt_time(t.duration) if t.duration else "") if x)
            children.append(discord.ui.TextDisplay(f"{head}\n## {t.link}" + (f"\n{sub}" if sub else "")))

            elapsed = player.elapsed()
            bar = progress_bar(elapsed, t.duration)
            if player.loading:
                pass
            elif t.duration and not paused:
                # Discord сам оновлює цю мітку щосекунди — «живий» таймер без редагувань
                ends = int(time.time() + max(t.duration - elapsed, 0))
                bar += f"\n-# ⏱ закінчиться <t:{ends}:R>"
            elif paused:
                bar += "\n-# ⏸ на паузі"
            children.append(discord.ui.TextDisplay(bar))
            children.append(discord.ui.Separator())

            meta = []
            if player.queue:
                meta.append(f"черга {len(player.queue)} · {fmt_time(player.queue_duration())}")
            if t.requester_id:
                meta.append(f"додав <@{t.requester_id}>")
            meta.append(player.status_line())
            nxt = f"**Далі:** {player.queue[0].link}\n" if player.queue else ""
            children.append(discord.ui.TextDisplay(nxt + "-# " + "  ·  ".join(meta)))
        elif player is not None:
            children.append(discord.ui.TextDisplay(
                "-# ⏹  НІЧОГО НЕ ГРАЄ\n### Черга закінчилась\nДодай ще щось командою `/play`"
            ))
            children.append(discord.ui.TextDisplay(f"-# {player.status_line()}"))
        else:
            children.append(discord.ui.TextDisplay("-# 🎶  ПЛЕЄР"))  # шаблон для add_view

        idle = t is None
        loop_on = bool(player and player.loop)
        children.append(discord.ui.ActionRow(
            _button("⏮️", "mb:prev", on_prev, disabled=not (player and player.history)),
            _button("▶️" if paused else "⏸️", "mb:toggle", on_toggle,
                    style=discord.ButtonStyle.primary, disabled=idle and player is not None),
            _button("⏭️", "mb:skip", on_skip, disabled=idle and player is not None),
            _button(LOOP_EMOJI[player.loop] if player else "🔁", "mb:loop", on_loop,
                    style=discord.ButtonStyle.success if loop_on else GREY),
            _button("🔀", "mb:shuffle", on_shuffle),
        ))
        children.append(discord.ui.ActionRow(
            _button("🔉", "mb:voldown", on_vol_down),
            _button("🔊", "mb:volup", on_vol_up),
            _button("📜", "mb:queue", on_queue, label="Черга"),
            _button("⏹️", "mb:stop", on_stop, label="Стоп", style=discord.ButtonStyle.danger),
        ))
        accent = MUTED if (paused or idle) else ACCENT
        self.add_item(discord.ui.Container(*children, accent_color=accent))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        vc = interaction.guild.voice_client if interaction.guild else None
        if not vc:
            await interaction.response.send_message("Я зараз нічого не граю.", ephemeral=True)
            return False
        voice = getattr(interaction.user, "voice", None)
        if not voice or voice.channel != vc.channel:
            await interaction.response.send_message("Зайди в мій голосовий канал, щоб керувати.", ephemeral=True)
            return False
        return True


class QueueView(discord.ui.View):
    PAGE = 10

    def __init__(self, player: GuildPlayer, page: int = 0):
        super().__init__(timeout=180)
        self.player = player
        self.page = page
        self._sync()

    def pages(self) -> int:
        return max(1, -(-len(self.player.queue) // self.PAGE))

    def _sync(self) -> None:
        self.page = min(self.page, self.pages() - 1)
        self.back.disabled = self.page == 0
        self.forward.disabled = self.page >= self.pages() - 1

    def build_embed(self) -> discord.Embed:
        p = self.player
        lines = []
        if p.current:
            lines.append(f"**Зараз:** {p.current.link} · `{fmt_time(p.current.duration)}`\n")
        start = self.page * self.PAGE
        for i, t in enumerate(list(p.queue)[start:start + self.PAGE], start + 1):
            lines.append(f"`{i:>2}.` {t.link} · `{fmt_time(t.duration)}`")
        if not p.queue:
            lines.append("_Черга порожня._")
        e = discord.Embed(title="📜 Черга", description="\n".join(lines), color=ACCENT)
        e.set_footer(
            text=f"Сторінка {self.page + 1}/{self.pages()} · {len(p.queue)} треків · {fmt_time(p.queue_duration())}"
        )
        return e

    @discord.ui.button(emoji="◀️", style=GREY)
    async def back(self, interaction: discord.Interaction, _):
        self.page -= 1
        self._sync()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(emoji="▶️", style=GREY)
    async def forward(self, interaction: discord.Interaction, _):
        self.page += 1
        self._sync()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)


# ─── Бот і команди ──────────────────────────────────────────────────────────

class MusicBot(commands.Bot):
    async def setup_hook(self) -> None:
        self.add_view(PanelLayout())
        synced = await self.tree.sync()
        log.info("synced %d slash commands", len(synced))
        self.loop.create_task(self.heartbeat())

    async def heartbeat(self) -> None:
        """Раз на хвилину пише час у data/alive, поки бот на зв'язку з Discord: зовнішній сторож
        (voice-monitor/watchdog.py) перезапускає сервіс, якщо файл давно не оновлювався — тобто бот завис."""
        path = os.getenv("ALIVE_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "alive"))
        while not self.is_closed():
            if self.is_ready():
                try:
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with open(path, "w") as f:
                        f.write(str(int(time.time())))
                except OSError:
                    log.exception("heartbeat write failed")
            await asyncio.sleep(60)


intents = discord.Intents.default()
bot = MusicBot(command_prefix=commands.when_mentioned, intents=intents, help_command=None,
               allowed_mentions=discord.AllowedMentions.none())


@bot.event
async def on_ready():
    log.info("logged in as %s (%s guilds)", bot.user, len(bot.guilds))
    await bot.change_presence(activity=discord.Activity(type=discord.ActivityType.listening, name="/play · /help"))


@bot.event
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    player = players.get(member.guild.id)
    if not player:
        return
    if member.id == bot.user.id and after.channel is None:
        await player.destroy("🔌 Мене відключили від каналу.")
        return
    player.check_alone()


def music_channel(guild: discord.Guild | None) -> discord.TextChannel | None:
    if not guild or not MUSIC_CHANNEL:
        return None
    return discord.utils.get(guild.text_channels, name=MUSIC_CHANNEL)


async def only_in_music(interaction: discord.Interaction) -> bool:
    """Музика — лише в #music, щоб пульт і повідомлення бота не розліталися по всьому серверу."""
    ch = music_channel(interaction.guild)
    cmd = interaction.command.name if interaction.command else ""
    if not ch or cmd in ANYWHERE or interaction.type != discord.InteractionType.application_command:
        return True
    here = interaction.channel
    if here and (here.id == ch.id or getattr(here, "parent_id", None) == ch.id):
        return True
    await interaction.response.send_message(f"🎵 Музика керується лише в {ch.mention} — переходь туди 🙂", ephemeral=True)
    return False


bot.tree.interaction_check = only_in_music


async def reply(interaction: discord.Interaction, text: str, *, ephemeral: bool = True) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=ephemeral)
    else:
        await interaction.response.send_message(text, ephemeral=ephemeral)


def in_my_voice(interaction: discord.Interaction) -> str | None:
    """Повертає текст помилки, якщо користувач не може керувати плеєром."""
    vc = interaction.guild.voice_client
    if not vc:
        return "Я зараз нічого не граю."
    voice = getattr(interaction.user, "voice", None)
    if not voice or voice.channel != vc.channel:
        return "Зайди в мій голосовий канал, щоб керувати."
    return None


@bot.tree.command(name="play", description="Грати трек або плейлист (назва чи посилання)")
@app_commands.describe(query="Назва треку або посилання (YouTube, SoundCloud, Spotify), плейлист теж")
@app_commands.guild_only()
async def play_cmd(interaction: discord.Interaction, query: str):
    voice = getattr(interaction.user, "voice", None)
    if not voice or not voice.channel:
        await reply(interaction, "Спершу зайди в голосовий канал 🎧")
        return

    vc = interaction.guild.voice_client
    if vc and vc.channel != voice.channel and any(not m.bot for m in vc.channel.members):
        await reply(interaction, f"Я вже граю в {vc.channel.mention}.")
        return

    await interaction.response.defer(thinking=True)
    try:
        tracks = await search_tracks(query, interaction.user.id)
    except Exception as e:  # noqa: BLE001
        log.warning("search failed: %s", e)
        tracks = []
    if not tracks:
        await interaction.followup.send("🔍 Нічого не знайдено.", ephemeral=True)
        return

    if not vc:
        vc = await voice.channel.connect()
    elif vc.channel != voice.channel:
        await vc.move_to(voice.channel)

    player = get_player(interaction.guild)
    player.text_channel = music_channel(interaction.guild) or interaction.channel
    was_idle = player.current is None and not player.queue
    player.queue.extend(tracks)

    if len(tracks) > 1:
        total = fmt_time(sum(t.duration for t in tracks))
        text = f"➕ {interaction.user.mention} додав плейлист: **{len(tracks)}** треків · `{total}`"
    elif was_idle:
        text = f"▶️ {interaction.user.mention} вмикає {tracks[0].link}"
    else:
        text = f"➕ {interaction.user.mention} додав {tracks[0].link} · #{len(player.queue)} у черзі"
    msg = await interaction.followup.send(text, wait=True, suppress_embeds=True)
    await msg.delete(delay=NOTICE_TTL)

    player.start()
    if not was_idle:
        await player.update_panel()


@bot.tree.command(name="skip", description="Пропустити трек")
@app_commands.guild_only()
async def skip_cmd(interaction: discord.Interaction):
    if err := in_my_voice(interaction):
        return await reply(interaction, err)
    ok = get_player(interaction.guild).skip()
    await reply(interaction, "⏭️ Пропущено." if ok else "Нічого не грає.")


@bot.tree.command(name="previous", description="Попередній трек")
@app_commands.guild_only()
async def previous_cmd(interaction: discord.Interaction):
    if err := in_my_voice(interaction):
        return await reply(interaction, err)
    ok = get_player(interaction.guild).previous()
    await reply(interaction, "⏮️ Повертаю попередній." if ok else "Немає попереднього треку.")


@bot.tree.command(name="pause", description="Пауза / продовжити")
@app_commands.guild_only()
async def pause_cmd(interaction: discord.Interaction):
    if err := in_my_voice(interaction):
        return await reply(interaction, err)
    player = get_player(interaction.guild)
    if player.paused:
        player.resume()
        await reply(interaction, "▶️ Продовжую.")
    elif player.pause():
        await reply(interaction, "⏸️ Пауза.")
    else:
        await reply(interaction, "Нічого не грає.")
    await player.update_panel()


@bot.tree.command(name="stop", description="Зупинити музику і вийти з каналу")
@app_commands.guild_only()
async def stop_cmd(interaction: discord.Interaction):
    if err := in_my_voice(interaction):
        return await reply(interaction, err)
    await reply(interaction, "⏹️ Зупинено.")
    await get_player(interaction.guild).destroy(f"⏹ Зупинив {interaction.user.mention}.")


@bot.tree.command(name="queue", description="Показати чергу")
@app_commands.guild_only()
async def queue_cmd(interaction: discord.Interaction):
    view = QueueView(get_player(interaction.guild))
    await interaction.response.send_message(embed=view.build_embed(), view=view, ephemeral=True)


@bot.tree.command(name="nowplaying", description="Перенести пульт плеєра вниз чату")
@app_commands.guild_only()
async def nowplaying_cmd(interaction: discord.Interaction):
    player = players.get(interaction.guild_id)
    if not player or not player.current:
        return await reply(interaction, "Нічого не грає.")
    player.text_channel = music_channel(interaction.guild) or interaction.channel
    await reply(interaction, "👇 Пульт тут.")
    await player.repost_panel()


@bot.tree.command(name="volume", description="Гучність 0–150%")
@app_commands.describe(level="Гучність у відсотках")
@app_commands.guild_only()
async def volume_cmd(interaction: discord.Interaction, level: app_commands.Range[int, 0, 150]):
    if err := in_my_voice(interaction):
        return await reply(interaction, err)
    player = get_player(interaction.guild)
    player.set_volume(level / 100)
    await reply(interaction, f"🔊 Гучність: **{level}%**")
    await player.update_panel()


@bot.tree.command(name="loop", description="Повтор: вимкнено / трек / черга")
@app_commands.describe(mode="Режим повтору")
@app_commands.choices(mode=[
    app_commands.Choice(name="вимкнено", value=LOOP_OFF),
    app_commands.Choice(name="поточний трек", value=LOOP_TRACK),
    app_commands.Choice(name="вся черга", value=LOOP_QUEUE),
])
@app_commands.guild_only()
async def loop_cmd(interaction: discord.Interaction, mode: app_commands.Choice[int]):
    if err := in_my_voice(interaction):
        return await reply(interaction, err)
    player = get_player(interaction.guild)
    player.loop = mode.value
    await reply(interaction, f"{LOOP_EMOJI[mode.value]} Повтор: **{mode.name}**")
    await player.update_panel()


@bot.tree.command(name="seek", description="Перемотати на позицію, напр. 1:30")
@app_commands.describe(position="Час: 90, 1:30 або 1:02:03")
@app_commands.guild_only()
async def seek_cmd(interaction: discord.Interaction, position: str):
    if err := in_my_voice(interaction):
        return await reply(interaction, err)
    seconds = parse_time(position)
    if seconds is None:
        return await reply(interaction, "Формат часу: `90`, `1:30` або `1:02:03`.")
    ok = get_player(interaction.guild).seek(seconds)
    await reply(interaction, f"⏩ Перемотую на `{fmt_time(seconds)}`." if ok else "Нічого не грає.")


@bot.tree.command(name="shuffle", description="Перемішати чергу")
@app_commands.guild_only()
async def shuffle_cmd(interaction: discord.Interaction):
    if err := in_my_voice(interaction):
        return await reply(interaction, err)
    player = get_player(interaction.guild)
    if len(player.queue) < 2:
        return await reply(interaction, "Нема чого перемішувати.")
    player.shuffle()
    await reply(interaction, f"🔀 Перемішано {len(player.queue)} треків.")
    await player.update_panel()


@bot.tree.command(name="remove", description="Прибрати трек з черги за номером")
@app_commands.describe(position="Номер у черзі (/queue)")
@app_commands.guild_only()
async def remove_cmd(interaction: discord.Interaction, position: int):
    if err := in_my_voice(interaction):
        return await reply(interaction, err)
    player = get_player(interaction.guild)
    if not 1 <= position <= len(player.queue):
        return await reply(interaction, "Немає треку з таким номером.")
    items = list(player.queue)
    removed = items.pop(position - 1)
    player.queue = deque(items)
    await reply(interaction, f"🗑️ Прибрав {removed.link}")
    await player.update_panel()


@bot.tree.command(name="clear", description="Очистити чергу (поточний трек грає далі)")
@app_commands.guild_only()
async def clear_cmd(interaction: discord.Interaction):
    if err := in_my_voice(interaction):
        return await reply(interaction, err)
    player = get_player(interaction.guild)
    player.queue.clear()
    await reply(interaction, "🧹 Чергу очищено.")
    await player.update_panel()


HELP_START = (
    "## 🎧 Як користуватись ботом\n"
    "1. Зайди в **голосовий канал**.\n"
    "2. Напиши `/play` і назву пісні або посилання з YouTube, SoundCloud чи Spotify.\n"
    "-# Приклади: `/play lofi hip hop` · `/play https://youtu.be/…` · `/play https://open.spotify.com/…` · плейлисти й альбоми теж працюють\n"
    "-# Spotify сам звук не віддає, тож бот знаходить ту саму пісню на YouTube\n"
    "3. З'явиться **пульт** — керуй музикою кнопками під ним."
)
HELP_BUTTONS = (
    "### 🎛️ Кнопки пульта\n"
    "⏮️ попередній  ·  ⏸️ пауза / ▶️ далі  ·  ⏭️ наступний\n"
    "🔁 повтор: вимк. → 🔂 трек → 🔁 черга  ·  🔀 перемішати\n"
    "🔉 🔊 гучність ±10%  ·  📜 **Черга** — список треків  ·  ⏹️ **Стоп** — вийти з каналу\n"
    "-# Керувати можуть лише ті, хто в одному голосовому каналі з ботом."
)
HELP_COMMANDS = (
    "### ⌨️ Команди\n"
    "`/play` — грати або додати в чергу\n"
    "`/pause` — пауза / продовжити\n"
    "`/skip` · `/previous` — наступний / попередній трек\n"
    "`/seek 1:30` — перемотати на потрібний момент\n"
    "`/loop` — повтор: вимкнено / трек / вся черга\n"
    "`/volume 80` — гучність 0–150%\n"
    "`/queue` — показати чергу\n"
    "`/shuffle` · `/remove 3` · `/clear` — перемішати / прибрати №3 / очистити чергу\n"
    "`/nowplaying` — перенести пульт вниз чату\n"
    "`/stop` — зупинити й вийти з каналу\n"
    "`/info` — про бота, звідки музика, код на GitHub"
)
HELP_TIPS = (
    "-# 💡 Бот сам вийде, якщо 5 хв нічого не грає або 1 хв у каналі нікого немає. "
    "Якщо пульт загубився вгорі чату — `/nowplaying`."
)


class HelpLayout(discord.ui.LayoutView):
    def __init__(self):
        super().__init__(timeout=None)
        sep = discord.ui.Separator
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay(HELP_START),
            sep(),
            discord.ui.TextDisplay(HELP_BUTTONS),
            sep(),
            discord.ui.TextDisplay(HELP_COMMANDS),
            sep(),
            discord.ui.TextDisplay(HELP_TIPS),
            accent_color=ACCENT,
        ))


@bot.tree.command(name="help", description="Як користуватись музичним ботом")
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def help_cmd(interaction: discord.Interaction):
    await interaction.response.send_message(view=HelpLayout(), ephemeral=True)


INFO_SOURCES = (
    "### 🎵 Звідки музика\n"
    "▸ **YouTube** і **YouTube Music**: відео, плейлисти й пошук за назвою\n"
    "▸ **SoundCloud**: треки й плейлисти\n"
    "▸ **Spotify**: трек, альбом, плейлист. Spotify шифрує звук (DRM), тому бот бере "
    "назву й виконавця і знаходить ту саму пісню на YouTube\n"
    "-# Просто текст у `/play` шукається на YouTube."
)
INFO_HOW = (
    "### ⚙️ Як це працює\n"
    "**yt-dlp** завантажує аудіо потоком (без збереження на диск) → **FFmpeg** декодує → "
    "бот кодує в **Opus 192 кбіт/с** і шле в голосовий канал.\n"
    "Нічого не записується і не зберігається: тільки черга в пам'яті, поки бот у каналі. "
    "yt-dlp оновлюється щодня, бо YouTube часто змінює сайт."
)


class InfoLayout(discord.ui.LayoutView):
    def __init__(self, client: commands.Bot):
        super().__init__(timeout=None)
        me = client.user
        playing = sum(1 for p in players.values() if p.current)
        head = (
            f"## ℹ️ {me.name if me else 'Музичний бот'}\n"
            "Музичний бот для Discord з одним пультом на сервер: обкладинка, живий прогрес і кнопки "
            "в одному повідомленні, без спаму в чат.\n"
            f"-# Серверів: **{len(client.guilds)}** · грає зараз: **{playing}** · "
            f"онлайн з <t:{int(BOT_STARTED)}:R>"
        )
        top = (
            discord.ui.Section(discord.ui.TextDisplay(head), accessory=discord.ui.Thumbnail(me.display_avatar.url))
            if me else discord.ui.TextDisplay(head)
        )
        versions = (
            f"-# 🛠️ Python {sys.version.split()[0]} · discord.py {discord.__version__} · "
            f"yt-dlp {yt_dlp.version.__version__} · працює на Proxmox (Debian 12)"
        )
        self.add_item(discord.ui.Container(
            top,
            discord.ui.Separator(),
            discord.ui.TextDisplay(INFO_SOURCES),
            discord.ui.Separator(),
            discord.ui.TextDisplay(INFO_HOW),
            discord.ui.Separator(),
            discord.ui.TextDisplay(versions),
            discord.ui.ActionRow(
                discord.ui.Button(label="Код на GitHub", emoji="💻", url=REPO_URL),
            ),
            accent_color=ACCENT,
        ))


@bot.tree.command(name="info", description="Про бота: що він уміє, звідки музика, код на GitHub")
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def info_cmd(interaction: discord.Interaction):
    await interaction.response.send_message(view=InfoLayout(bot), ephemeral=True)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    log.exception("command error", exc_info=error)
    try:
        await reply(interaction, "⚠️ Щось пішло не так. Спробуй ще раз.")
    except discord.HTTPException:
        pass


def main() -> None:
    if not TOKEN:
        raise SystemExit("DISCORD_TOKEN не задано (див. .env.example)")
    discord.utils.setup_logging(level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO))
    bot.run(TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
