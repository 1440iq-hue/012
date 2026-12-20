import asyncio
from collections import deque
from dataclasses import dataclass
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import time
import urllib.parse
import urllib.request
import discord
from discord import app_commands
from discord.ext import commands
import yt_dlp
import imageio_ffmpeg

DEFAULT_VOLUME = 0.25
MIN_VOLUME = 0.0
MAX_VOLUME = 1.5
VOLUME_STEP = 0.10
ALLOWED_ROLE_IDS: set[int] = {1577706621109539058, 1576560844785975306, 1576560846937530411, 1576560849781522515, 1576560855019954449}
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR))).expanduser()
DATA_DIR.mkdir(parents=True, exist_ok=True)

def data_file(name: str) -> Path:
    """Использует постоянную папку DATA_DIR и переносит старые JSON-файлы один раз."""
    target = DATA_DIR / name
    legacy = BASE_DIR / name
    if target.resolve() != legacy.resolve() and not target.exists() and legacy.exists():
        shutil.copy2(legacy, target)
        print(f"[data] Перенесён файл {name} в {DATA_DIR}")
    return target

SAVES_FILE = data_file("saved_tracks.json")
CONFIG_FILE = data_file("player_config.json")
BANNER_CANDIDATES = [BASE_DIR / "banner.png", BASE_DIR / "banner.jpg", BASE_DIR / "banner.jpeg", BASE_DIR / "banner.webp"]
NO_ROLE_MESSAGE = "У тебя нет нужной роли для управления музыкальным ботом."
FFMPEG_BEFORE_OPTIONS = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"

def detect_ffmpeg() -> str:
    """Находит системный FFmpeg или бинарник, поставляемый imageio-ffmpeg."""
    found = shutil.which("ffmpeg")
    if found:
        return found

    bundled_ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    if not os.path.isfile(bundled_ffmpeg):
        raise RuntimeError(f"Бинарник FFmpeg не найден: {bundled_ffmpeg}")
    if not os.access(bundled_ffmpeg, os.X_OK):
        raise RuntimeError(f"У бинарника FFmpeg нет права на запуск: {bundled_ffmpeg}")
    return bundled_ffmpeg


FFMPEG_EXECUTABLE = detect_ffmpeg()
print(f"[ffmpeg] Используется: {FFMPEG_EXECUTABLE}")
try:
    print(f"[ffmpeg] Версия: {imageio_ffmpeg.get_ffmpeg_version()}")
except Exception as exc:
    print(f"[ffmpeg] Не удалось определить версию: {exc}")

def _resolve_cookies_file() -> Path | None:
    """Ищет cookies.txt: сначала файл рядом с bot.py, затем переменная окружения YTDL_COOKIES.

    YTDL_COOKIES может содержать содержимое cookies.txt как есть или в base64 —
    это удобно для хостингов, где файлы задаются через переменные окружения.
    """
    local = BASE_DIR / "cookies.txt"
    if local.exists() and local.is_file() and local.stat().st_size > 0:
        return local
    raw = os.getenv("YTDL_COOKIES", "").strip()
    if not raw:
        return None
    import base64
    try:
        if "	" not in raw and "Netscape" not in raw:
            raw = base64.b64decode(raw).decode("utf-8")
    except Exception as exc:
        print(f"[yt-dlp] Не удалось декодировать YTDL_COOKIES из base64: {exc}")
        return None
    if not raw.strip():
        return None
    target = DATA_DIR / "cookies.txt"
    try:
        target.write_text(raw, encoding="utf-8")
        return target
    except Exception as exc:
        print(f"[yt-dlp] Не удалось записать cookies из YTDL_COOKIES: {exc}")
        return None

COOKIES_FILE = _resolve_cookies_file()
if COOKIES_FILE is not None:
    print(f"[yt-dlp] Используется cookies.txt: {COOKIES_FILE} ({COOKIES_FILE.stat().st_size} байт)")
else:
    print("[yt-dlp] ВНИМАНИЕ: cookies.txt не найден и YTDL_COOKIES не задан — YouTube может требовать вход")

def _yt_dlp_base_options() -> dict:
    opts = {
        "format": "bestaudio/best*/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "extractor_retries": 3,
        "retries": 3,
        "fragment_retries": 3,
        "ffmpeg_location": FFMPEG_EXECUTABLE,
        "js_runtimes": {"deno": {}},
    }
    if COOKIES_FILE is not None:
        opts["cookiefile"] = str(COOKIES_FILE)
    return opts

YTDL_OPTIONS: dict = _yt_dlp_base_options()
YTDL_OPTIONS["default_search"] = "ytsearch"
ytdl = yt_dlp.YoutubeDL(YTDL_OPTIONS)
sc_options = _yt_dlp_base_options()
sc_options["default_search"] = "scsearch"
sc_ytdl = yt_dlp.YoutubeDL(sc_options)
# Отдельный экземпляр для поиска: ignoreerrors позволяет пропускать DRM-треки
# и брать следующий результат, а не падать на первом же.
sc_search_options = _yt_dlp_base_options()
sc_search_options["default_search"] = "scsearch"
sc_search_options["ignoreerrors"] = True
sc_search_ytdl = yt_dlp.YoutubeDL(sc_search_options)

def load_token() -> str:
    for env_name in ("BOT_TOKEN", "DISCORD_TOKEN", "TOKEN"):
        val = os.getenv(env_name, "").strip()
        if val:
            return val
    tf = BASE_DIR / "token.txt"
    return tf.read_text(encoding="utf-8").strip() if tf.exists() else "ВСТАВЬ_СЮДА_ТОКЕН_БОТА"

def has_allowed_role(member: discord.abc.User | discord.Member | None) -> bool:
    return isinstance(member, discord.Member) and (not ALLOWED_ROLE_IDS or any(r.id in ALLOWED_ROLE_IDS for r in member.roles))

def resolve_spotify_query(query: str) -> str:
    cleaned = query.strip()
    if "open.spotify.com" not in cleaned and "spotify:track:" not in cleaned:
        return cleaned
    track_url = f"https://open.spotify.com/track/{cleaned.split('spotify:track:', 1)[1].split('?', 1)[0]}" if cleaned.startswith("spotify:track:") else cleaned
    try:
        req = urllib.request.Request("https://open.spotify.com/oembed?url=" + urllib.parse.quote(track_url, safe=""), headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            title = (json.loads(resp.read().decode("utf-8")).get("title") or "").strip()
            if title:
                return title
    except Exception:
        pass
    m = re.search(r"/track/([A-Za-z0-9]+)", track_url)
    return f"spotify track {m.group(1)}" if m else cleaned

def _lookup_oembed(url: str) -> tuple[str, str] | None:
    """Возвращает (название, автор) через oEmbed YouTube/SoundCloud, без yt-dlp."""
    if not url.startswith(("http://", "https://")):
        return None
    apis: list[str] = []
    if "youtube.com" in url or "youtu.be" in url:
        apis.append("https://www.youtube.com/oembed?url=")
    if "soundcloud.com" in url or "snd.sc" in url:
        apis.append("https://soundcloud.com/oembed?url=")
    if not apis:
        apis = ["https://www.youtube.com/oembed?url=", "https://soundcloud.com/oembed?url="]
    for api in apis:
        try:
            req = urllib.request.Request(api + urllib.parse.quote(url, safe=""), headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=6) as resp:
                d = json.loads(resp.read().decode("utf-8"))
                t, a = (d.get("title") or "").strip(), (d.get("author_name") or "").strip()
                if t:
                    return t, a
        except Exception:
            continue
    return None

def _lookup_yt_title_fallback(url: str) -> str | None:
    if "youtube.com" not in url and "youtu.be" not in url:
        return None
    meta = _lookup_oembed(url)
    if not meta:
        return None
    t, a = meta
    return f"{t} {a}" if (t and a) else (t or None)

def _lookup_title_fallback(url: str) -> str | None:
    """oEmbed-название трека: работает и для YouTube, и для SoundCloud, без yt-dlp."""
    meta = _lookup_oembed(url)
    if not meta:
        return None
    t, a = meta
    return f"{t} {a}".strip() or None

def format_clock(seconds: int | float | None) -> str:
    if seconds is None:
        return "--:--"
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    return f"{hours}:{mins:02d}:{secs:02d}" if hours else f"{mins:02d}:{secs:02d}"

def build_progress_block(current_sec: float, duration_sec: int | None) -> str:
    if not duration_sec or duration_sec <= 0:
        return f"`LIVE / ∞` 🔵\n{'─' * 22}\n`{format_clock(current_sec)}`"
    clamped = max(0.0, min(float(duration_sec), current_sec))
    pos = max(0, min(18, int(round((clamped / float(duration_sec)) * 18))))
    return f"`{format_clock(clamped)} / {format_clock(duration_sec)}`\n{('─' * pos) + '🔵' + ('─' * (18 - pos))}"

def build_audio_filter(speed: float, effect: str) -> str:
    filters: list[str] = []
    if effect == "nightcore":
        filters.append("asetrate=48000*1.25,aresample=48000")
    else:
        clamped = max(0.5, min(2.0, round(speed, 2)))
        if abs(clamped - 1.0) > 0.001:
            filters.append(f"atempo={clamped}")
    if effect == "bassboost":
        filters.append("bass=g=12:f=110:w=0.6,dynaudnorm")
    return ("-filter:a " + ",".join(filters)) if filters else ""

def load_json_dict(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}

def save_json_dict(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

def load_saved_tracks() -> dict[str, list[dict]]:
    return {str(k): v for k, v in load_json_dict(SAVES_FILE).items() if isinstance(v, list)}

def save_saved_tracks(data: dict[str, list[dict]]) -> None:
    save_json_dict(SAVES_FILE, data)

def get_banner_path(guild_id: int) -> Path | None:
    cfg = load_json_dict(CONFIG_FILE).get(str(guild_id), {})
    custom = cfg.get("banner_path")
    if custom:
        p = Path(custom)
        if not p.is_absolute():
            p = BASE_DIR / p
        if p.exists() and p.is_file():
            return p
    for c in BANNER_CANDIDATES:
        if c.exists() and c.is_file():
            return c
    return None

def set_guild_banner(guild_id: int, banner_path: str | None) -> None:
    cfg = load_json_dict(CONFIG_FILE)
    cfg.setdefault(str(guild_id), {})["banner_path"] = banner_path
    save_json_dict(CONFIG_FILE, cfg)

def extract_thumbnail_url(data: dict) -> str | None:
    thumb = data.get("thumbnail")
    if isinstance(thumb, str) and thumb.startswith(("http://", "https://")):
        return thumb
    for item in reversed(data.get("thumbnails") or []):
        if isinstance(item, dict) and isinstance(item.get("url"), str) and item["url"].startswith(("http://", "https://")):
            return item["url"]
    return None

@dataclass
class Track:
    title: str
    stream_url: str
    webpage_url: str | None
    thumbnail_url: str | None
    duration_sec: int | None
    duration_str: str
    requested_by: str
    query_or_url: str

class GuildMusicPlayer:
    def __init__(self, bot: commands.Bot, guild_id: int) -> None:
        self.bot, self.guild_id = bot, guild_id
        self.queue: deque[Track] = deque()
        self.history: list[Track] = []
        self.current: Track | None = None
        self.last_track: Track | None = None
        self.voice_client: discord.VoiceClient | None = None
        self.volume, self.speed = DEFAULT_VOLUME, 1.0
        self.effect, self.effect_label, self.repeat_mode = "normal", "Обычный", "off"
        self.panel_message: discord.Message | None = None
        self.suppress_next_after = False
        self.track_started_at = self.start_offset_sec = 0.0
        self._ticker_task: asyncio.Task | None = None

    def effective_speed_multiplier(self) -> float:
        return 1.25 if self.effect == "nightcore" else self.speed

    def get_elapsed_media_sec(self) -> float:
        if self.current is None:
            return 0.0
        elapsed = max(0.0, time.monotonic() - self.track_started_at) if (self.voice_client and self.voice_client.is_playing()) else 0.0
        pos = self.start_offset_sec + (elapsed * self.effective_speed_multiplier())
        return min(float(self.current.duration_sec), pos) if (self.current.duration_sec and self.current.duration_sec > 0) else pos

    def set_volume(self, new_volume: float) -> float:
        self.volume = max(MIN_VOLUME, min(MAX_VOLUME, round(new_volume, 2)))
        if self.voice_client and isinstance(self.voice_client.source, discord.PCMVolumeTransformer):
            self.voice_client.source.volume = self.volume
        return self.volume

    def _make_ffmpeg_source(self, stream_url: str, speed: float, effect: str, seek_sec: float = 0.0) -> discord.PCMVolumeTransformer:
        if not FFMPEG_EXECUTABLE:
            raise RuntimeError("FFmpeg не найден. Проверь установку imageio-ffmpeg и совместимость бинарника с контейнером.")
        before = f"{FFMPEG_BEFORE_OPTIONS} -ss {seek_sec:.1f}" if seek_sec > 0.5 else FFMPEG_BEFORE_OPTIONS
        opts = f"-vn {build_audio_filter(speed=speed, effect=effect)}".strip()
        src = discord.FFmpegPCMAudio(stream_url, executable=FFMPEG_EXECUTABLE, before_options=before, options=opts)
        return discord.PCMVolumeTransformer(src, volume=self.volume)

    async def _attach_fresh_stream(self, track: Track) -> Track:
        try:
            refreshed = await fetch_track(track.query_or_url, requested_by=track.requested_by, loop=self.bot.loop)
            refreshed.requested_by = track.requested_by
            return refreshed
        except Exception as exc:
            print(f"[Guild {self.guild_id}] Не удалось обновить поток: {exc}")
            return track

    async def apply_speed_or_effect(self, speed: float | None = None, effect: str | None = None, label: str | None = None) -> None:
        old_mult = self.effective_speed_multiplier()
        if speed is not None:
            self.speed = max(0.5, min(2.0, round(speed, 2)))
        if effect is not None:
            self.effect = effect
        if label is not None:
            self.effect_label = label
        vc = self.voice_client
        if vc and self.current and (vc.is_playing() or vc.is_paused()):
            pos = self.start_offset_sec + (max(0.0, time.monotonic() - self.track_started_at) * old_mult)
            self.start_offset_sec, self.track_started_at = pos, time.monotonic()
            fresh = await self._attach_fresh_stream(self.current)
            self.current = fresh
            new_src = self._make_ffmpeg_source(fresh.stream_url, speed=self.speed, effect=self.effect, seek_sec=pos if self.effective_speed_multiplier() > 0 else 0.0)
            self.suppress_next_after = True
            vc.stop()
            await asyncio.sleep(0.08)
            if vc.is_connected():
                vc.play(new_src, after=self._make_after_callback())
            self.suppress_next_after = False

    def _make_after_callback(self):
        def after_playback(error: Exception | None) -> None:
            if self.suppress_next_after:
                return
            if error:
                print(f"[Guild {self.guild_id}] Ошибка воспроизведения (after): {error!r}")
            try:
                future = asyncio.run_coroutine_threadsafe(self._on_track_finished(), self.bot.loop)
                future.add_done_callback(
                    lambda f: print(
                        f"[Guild {self.guild_id}] Ошибка перехода к следующему треку: {f.exception()}"
                    ) if not f.cancelled() and f.exception() else None
                )
            except Exception as exc:
                print(f"[Guild {self.guild_id}] Не удалось запланировать следующий трек: {exc}")
        return after_playback

    async def _on_track_finished(self) -> None:
        if self.current:
            finished = self.current
            if self.repeat_mode == "one":
                self.queue.appendleft(finished)
            elif self.repeat_mode == "queue":
                self.queue.append(finished)
            self.history.append(finished)
        await self.play_next()

    def build_embed(self, guild_id: int, user_id: int | None = None, status_note: str | None = None, banner_name: str | None = None) -> discord.Embed:
        vc = self.voice_client
        is_active = bool(vc and (vc.is_playing() or vc.is_paused()))
        embed = discord.Embed(title="🎵 ▶️ Играет | Клановый Плеер", color=discord.Color.from_rgb(88, 101, 242) if is_active else discord.Color.from_rgb(47, 49, 54))
        active = self.current or self.last_track
        if self.current:
            t_link = f"[{self.current.title}]({self.current.webpage_url})" if self.current.webpage_url else f"**{self.current.title}**"
            embed.description = f"**{t_link}**\n\n**Прогресс**\n{build_progress_block(self.get_elapsed_media_sec(), self.current.duration_sec)}"
            embed.add_field(name="👤 Заказал", value=self.current.requested_by, inline=True)
        else:
            embed.description = f"**Остановлено**\n\n**Прогресс**\n{build_progress_block(0.0, active.duration_sec if active else None)}"
            embed.add_field(name="👤 Заказал", value=active.requested_by if active else "—", inline=True)
        if active and active.thumbnail_url:
            embed.set_thumbnail(url=active.thumbnail_url)
        saves = load_saved_tracks()
        saved_count = len(saves.get(str(user_id), [])) if user_id is not None else sum(len(v) for v in saves.values())
        repeat_map = {"off": "Выкл", "one": "Трек", "queue": "Очередь"}
        embed.add_field(name="🔊 Громкость", value=f"{int(round(self.volume * 100))}%", inline=True)
        embed.add_field(name="🔁 Повтор", value=repeat_map.get(self.repeat_mode, "Выкл"), inline=True)
        embed.add_field(name="⚡ Эффекты", value=self.effect_label, inline=True)
        embed.add_field(name="💾 Сохранёнки", value=f"{saved_count} трек(ов)", inline=True)
        if self.queue:
            embed.add_field(name=f"📜 Очередь ({len(self.queue)})", value="\n".join(f"`{i}.` {t.title} (`{t.duration_str}`)" for i, t in enumerate(list(self.queue)[:3], start=1)), inline=False)
        if banner_name:
            embed.set_image(url=f"attachment://{banner_name}")
        embed.set_footer(text=status_note or "YouTube · Spotify · SoundCloud | Сохраняй РП-треки и включай их в один клик")
        return embed

    def _build_panel_payload(self, user_id: int | None = None, status_note: str | None = None) -> tuple[discord.Embed, discord.File | None]:
        banner = get_banner_path(self.guild_id)
        if banner is not None:
            return self.build_embed(self.guild_id, user_id, status_note, banner.name), discord.File(str(banner), filename=banner.name)
        return self.build_embed(self.guild_id, user_id, status_note, None), None

    async def refresh_panel(self, status_note: str | None = None, user_id: int | None = None, channel: discord.abc.Messageable | None = None) -> None:
        embed, file = self._build_panel_payload(user_id=user_id, status_note=status_note)
        target = channel or getattr(self.panel_message, "channel", None)
        # Панель удалена вручную или сообщение недоступно — создаём новую вместо тихого выхода.
        if self.panel_message is not None and target is not None:
            try:
                await self.panel_message.edit(embed=embed, attachments=[file] if file else [], view=PlayerMainView(self))
                return
            except discord.HTTPException:
                self.panel_message = None
        if target is None:
            return
        try:
            self.panel_message = await target.send(embed=embed, file=file, view=PlayerMainView(self))
        except discord.HTTPException as exc:
            print(f"[Guild {self.guild_id}] Не удалось создать панель: {exc}")

    def _ensure_ticker(self) -> None:
        if self._ticker_task is None or self._ticker_task.done():
            self._ticker_task = self.bot.loop.create_task(self._progress_loop())

    async def _progress_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(5)
                vc = self.voice_client
                if self.current is None or vc is None or not vc.is_connected():
                    break
                if vc.is_playing():
                    await self.refresh_panel()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            print(f"[Guild {self.guild_id}] Ошибка цикла прогресса: {exc}")

    async def play_next(self) -> None:
        if self.voice_client is None or not self.voice_client.is_connected():
            self.current = None
            await self.refresh_panel("Бот не подключён к голосовому каналу.")
            return
        if not self.queue:
            self.current = None
            await self.refresh_panel("Очередь завершена.")
            return
        fresh = await self._attach_fresh_stream(self.queue.popleft())
        if self.voice_client is None or not self.voice_client.is_connected():
            self.current = None
            await self.refresh_panel("Голосовое соединение прервано.")
            return
        print(f"[PLAY] Guild={self.guild_id} | Track={fresh.title} | connected={self.voice_client.is_connected()} | url={fresh.stream_url[:90]}")
        try:
            src = self._make_ffmpeg_source(fresh.stream_url, speed=self.speed, effect=self.effect, seek_sec=0.0)
            self.current = self.last_track = fresh
            self.start_offset_sec, self.track_started_at = 0.0, time.monotonic()
            self.voice_client.play(src, after=self._make_after_callback())
        except Exception as exc:
            print(f"[Guild {self.guild_id}] Не удалось запустить поток: {exc!r}")
            self.current = None
            await self.refresh_panel(f"Ошибка запуска потока: {exc}")
            return
        await asyncio.sleep(0.25)
        playing = bool(self.voice_client and self.voice_client.is_playing())
        paused = bool(self.voice_client and self.voice_client.is_paused())
        print(f"[PLAY-STATE] Guild={self.guild_id} | is_playing={playing} | is_paused={paused}")
        if not playing and not paused:
            self.current = None
            await self.refresh_panel("Поток не стартовал (проверь ffmpeg и ссылку).")
            return
        self._ensure_ticker()
        await self.refresh_panel()

    async def stop_playback(self, clear_queue: bool = True) -> None:
        if clear_queue:
            self.queue.clear()
        if self.current:
            self.last_track = self.current
        self.current, self.start_offset_sec = None, 0.0
        if self.voice_client and (self.voice_client.is_playing() or self.voice_client.is_paused()):
            self.suppress_next_after = True
            self.voice_client.stop()
            await asyncio.sleep(0.08)
            self.suppress_next_after = False
        await self.refresh_panel("Воспроизведение остановлено.")

class SavedTracksManageView(discord.ui.View):
    def __init__(self, player: GuildMusicPlayer, user_id: str, items: list[dict]) -> None:
        super().__init__(timeout=120)
        self.player, self.user_id, self.items, self.selected_index = player, user_id, items, 0
        opts = [discord.SelectOption(label=f"{i + 1}. {it['title'][:80]}", description=f"Длительность: {it.get('duration_str', '--:--')}", value=str(i)) for i, it in enumerate(items[:25])]
        sel = discord.ui.Select(placeholder="Выбери сохранённый трек...", options=opts, row=0)
        sel.callback = self.on_select_track
        self.add_item(sel)

    async def on_select_track(self, interaction: discord.Interaction) -> None:
        if not has_allowed_role(interaction.user):
            await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
            return
        self.selected_index = int(interaction.data["values"][0])
        await interaction.response.send_message(f"Выбран трек **#{self.selected_index + 1}**: `{self.items[self.selected_index]['title']}`.", ephemeral=True)

    @discord.ui.button(label="▶ Включить", style=discord.ButtonStyle.success, row=1)
    async def play_selected_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not has_allowed_role(interaction.user):
            await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
            return
        if not interaction.guild or not isinstance(interaction.user, discord.Member) or not interaction.channel or self.selected_index >= len(self.items):
            await interaction.response.send_message("Недоступно.", ephemeral=True)
            return
        try:
            await interaction.response.defer(ephemeral=True)
        except discord.NotFound:
            return
        msg = await enqueue_and_start(interaction.guild, interaction.channel, interaction.user, interaction.guild.voice_client, self.items[self.selected_index]["query_or_url"])
        await interaction.followup.send(msg, ephemeral=True)

    @discord.ui.button(label="🗑 Удалить", style=discord.ButtonStyle.danger, row=1)
    async def delete_selected_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not has_allowed_role(interaction.user):
            await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
            return
        saves = load_saved_tracks()
        ul = saves.get(self.user_id, [])
        if self.selected_index >= len(ul):
            await interaction.response.send_message("Нечего удалять.", ephemeral=True)
            return
        removed = ul.pop(self.selected_index)
        save_saved_tracks(saves)
        await self.player.refresh_panel(user_id=interaction.user.id)
        await interaction.response.send_message(f"Удалено: **{removed['title']}**.", ephemeral=True)

class SpeedAndEffectsSelect(discord.ui.Select):
    def __init__(self, player: GuildMusicPlayer) -> None:
        self.player = player
        opts = [
            discord.SelectOption(label="0.75x — Замедлить (Slowed)", value="speed_0.75", emoji="🐢"),
            discord.SelectOption(label="1.0x — Обычная скорость", value="speed_1.0", emoji="▶️"),
            discord.SelectOption(label="1.25x — Ускорить", value="speed_1.25", emoji="⚡"),
            discord.SelectOption(label="1.5x — Быстро", value="speed_1.5", emoji="🚀"),
            discord.SelectOption(label="Nightcore (Ускорение + питч)", value="eff_nightcore", emoji="✨"),
            discord.SelectOption(label="BassBoost (Вкл / Выкл)", value="eff_bassboost", emoji="🔊"),
        ]
        super().__init__(placeholder="🎚 Выбрать скорость или аудио-эффект...", min_values=1, max_values=1, options=opts, row=0)

    async def callback(self, interaction: discord.Interaction) -> None:
        if not has_allowed_role(interaction.user):
            await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
            return
        try:
            await interaction.response.defer()
        except discord.NotFound:
            return
        self.player.panel_message = interaction.message
        c = self.values[0]
        mapping = {
            "speed_0.75": (0.75, "normal", "0.75x (Slowed)"),
            "speed_1.0": (1.0, "normal", "Обычный (1.0x)"),
            "speed_1.25": (1.25, "normal", "1.25x"),
            "speed_1.5": (1.5, "normal", "1.5x"),
            "eff_nightcore": (1.25, "nightcore", "Nightcore"),
        }
        if c in mapping:
            sp, ef, lb = mapping[c]
            await self.player.apply_speed_or_effect(speed=sp, effect=ef, label=lb)
        elif c == "eff_bassboost":
            if self.player.effect == "bassboost":
                await self.player.apply_speed_or_effect(effect="normal", label=f"Обычный ({self.player.speed:.2f}x)")
            else:
                await self.player.apply_speed_or_effect(effect="bassboost", label="BassBoost")
        await self.player.refresh_panel(status_note=f"Применён режим: {self.player.effect_label}", user_id=interaction.user.id)

class PlayerMainView(discord.ui.View):
    def __init__(self, player: GuildMusicPlayer) -> None:
        super().__init__(timeout=None)
        self.player = player
        self.add_item(SpeedAndEffectsSelect(player))

    async def _guard(self, interaction: discord.Interaction, require_voice: bool = True) -> bool:
        if not has_allowed_role(interaction.user):
            await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
            return False
        if not require_voice:
            return True
        uch = getattr(interaction.user.voice, "channel", None)
        bch = getattr(self.player.voice_client, "channel", None)
        if uch is None:
            await interaction.response.send_message("Зайди в голосовой канал.", ephemeral=True)
            return False
        if bch and uch != bch:
            await interaction.response.send_message("Нужно быть в том же голосовом канале, что и бот.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Назад", style=discord.ButtonStyle.secondary, emoji="⏮️", row=1)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._guard(interaction) or not self.player.history:
            if has_allowed_role(interaction.user):
                await interaction.response.send_message("История треков пуста.", ephemeral=True)
            return
        try:
            await interaction.response.defer()
        except discord.NotFound:
            return
        self.player.panel_message = interaction.message
        if self.player.current:
            self.player.queue.appendleft(self.player.current)
        self.player.queue.appendleft(self.player.history.pop())
        if self.player.voice_client and (self.player.voice_client.is_playing() or self.player.voice_client.is_paused()):
            self.player.voice_client.stop()
        else:
            await self.player.play_next()

    @discord.ui.button(label="Пауза/Пуск", style=discord.ButtonStyle.primary, emoji="⏯️", row=1)
    async def pause_resume_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._guard(interaction) or not interaction.guild or not isinstance(interaction.user, discord.Member):
            return
        self.player.panel_message = interaction.message
        vc = self.player.voice_client
        if vc and vc.is_paused():
            vc.resume()
            self.player.track_started_at = time.monotonic()
            try:
                await interaction.response.defer()
            except discord.NotFound:
                return
            await self.player.refresh_panel("Воспроизведение продолжено.", user_id=interaction.user.id)
            return
        if vc and vc.is_playing():
            self.player.start_offset_sec += max(0.0, time.monotonic() - self.player.track_started_at) * self.player.effective_speed_multiplier()
            vc.pause()
            try:
                await interaction.response.defer()
            except discord.NotFound:
                return
            await self.player.refresh_panel("Пауза.", user_id=interaction.user.id)
            return
        try:
            await interaction.response.defer()
        except discord.NotFound:
            return
        vc_conn, err = await connect_to_user_voice(interaction.user, interaction.guild.voice_client, self.player)
        if err or vc_conn is None:
            await interaction.followup.send(err or "Ошибка подключения.", ephemeral=True)
            return
        if not self.player.queue:
            if self.player.last_track:
                self.player.queue.append(self.player.last_track)
            else:
                ul = load_saved_tracks().get(str(interaction.user.id), [])
                if not ul:
                    await interaction.followup.send("Очередь и сохранёнки пусты. Используй `/play`.", ephemeral=True)
                    return
                self.player.queue.append(await fetch_track(ul[0]["query_or_url"], interaction.user.display_name, self.player.bot.loop))
        await self.player.play_next()

    @discord.ui.button(label="Дальше", style=discord.ButtonStyle.secondary, emoji="⏭️", row=1)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._guard(interaction):
            return
        vc = self.player.voice_client
        if vc and (vc.is_playing() or vc.is_paused()):
            self.player.panel_message = interaction.message
            try:
                await interaction.response.defer()
            except discord.NotFound:
                return
            vc.stop()
        elif self.player.queue:
            self.player.panel_message = interaction.message
            try:
                await interaction.response.defer()
            except discord.NotFound:
                return
            await self.player.play_next()
        else:
            await interaction.response.send_message("Нет активного трека и треков в очереди.", ephemeral=True)

    @discord.ui.button(label="Повтор", style=discord.ButtonStyle.secondary, emoji="🔁", row=2)
    async def repeat_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._guard(interaction, require_voice=False):
            return
        order = ["off", "one", "queue"]
        self.player.repeat_mode = order[(order.index(self.player.repeat_mode) + 1) % 3]
        self.player.panel_message = interaction.message
        try:
            await interaction.response.defer()
        except discord.NotFound:
            return
        await self.player.refresh_panel(f"Режим повтора: {self.player.repeat_mode}", user_id=interaction.user.id)

    @discord.ui.button(label="Громче (+10%)", style=discord.ButtonStyle.secondary, emoji="🔊", row=2)
    async def vol_up_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._guard(interaction, require_voice=False):
            return
        v = self.player.set_volume(self.player.volume + VOLUME_STEP)
        self.player.panel_message = interaction.message
        try:
            await interaction.response.defer()
        except discord.NotFound:
            return
        await self.player.refresh_panel(f"Громкость: {int(round(v * 100))}%", user_id=interaction.user.id)

    @discord.ui.button(label="Тише (-10%)", style=discord.ButtonStyle.secondary, emoji="🔉", row=2)
    async def vol_down_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._guard(interaction, require_voice=False):
            return
        v = self.player.set_volume(self.player.volume - VOLUME_STEP)
        self.player.panel_message = interaction.message
        try:
            await interaction.response.defer()
        except discord.NotFound:
            return
        await self.player.refresh_panel(f"Громкость: {int(round(v * 100))}%", user_id=interaction.user.id)

    @discord.ui.button(label="Сохранить", style=discord.ButtonStyle.success, emoji="💾", row=3)
    async def save_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._guard(interaction, require_voice=False):
            return
        target = self.player.current or self.player.last_track
        if not target:
            await interaction.response.send_message("Нет трека для сохранения.", ephemeral=True)
            return
        saves = load_saved_tracks()
        ul = saves.setdefault(str(interaction.user.id), [])
        if any(x.get("query_or_url") == target.query_or_url for x in ul):
            await interaction.response.send_message(f"**{target.title}** уже в сохранёнках.", ephemeral=True)
            return
        ul.append({"title": target.title, "duration_str": target.duration_str, "query_or_url": target.query_or_url})
        save_saved_tracks(saves)
        self.player.panel_message = interaction.message
        await self.player.refresh_panel(f"Сохранено: {target.title}", user_id=interaction.user.id)
        await interaction.response.send_message(f"Сохранено (#{len(ul)}): **{target.title}**.", ephemeral=True)

    @discord.ui.button(label="Сохранёнки", style=discord.ButtonStyle.secondary, emoji="📂", row=3)
    async def saved_menu_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._guard(interaction, require_voice=False):
            return
        ul = load_saved_tracks().get(str(interaction.user.id), [])
        if not ul:
            await interaction.response.send_message("У тебя пока нет сохранённых треков.", ephemeral=True)
            return
        await interaction.response.send_message("Выбери трек из списка для запуска или удаления:", view=SavedTracksManageView(self.player, str(interaction.user.id), ul), ephemeral=True)

    @discord.ui.button(label="Мешать", style=discord.ButtonStyle.secondary, emoji="🔀", row=4)
    async def shuffle_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._guard(interaction, require_voice=False):
            return
        if len(self.player.queue) < 2:
            await interaction.response.send_message("В очереди меньше 2 треков.", ephemeral=True)
            return
        items = list(self.player.queue)
        random.shuffle(items)
        self.player.queue = deque(items)
        self.player.panel_message = interaction.message
        try:
            await interaction.response.defer()
        except discord.NotFound:
            return
        await self.player.refresh_panel("Очередь перемешана.", user_id=interaction.user.id)

    @discord.ui.button(label="Очередь", style=discord.ButtonStyle.secondary, emoji="📜", row=4)
    async def queue_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._guard(interaction, require_voice=False):
            return
        if not self.player.queue:
            await interaction.response.send_message("Очередь сейчас пуста.", ephemeral=True)
            return
        await interaction.response.send_message("\n".join(f"`{i}.` {t.title} (`{t.duration_str}`)" for i, t in enumerate(list(self.player.queue)[:20], start=1)), ephemeral=True)

    @discord.ui.button(label="Стоп", style=discord.ButtonStyle.danger, emoji="⏹️", row=4)
    async def stop_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._guard(interaction):
            return
        self.player.panel_message = interaction.message
        try:
            await interaction.response.defer()
        except discord.NotFound:
            return
        await self.player.stop_playback(clear_queue=True)
        if self.player.voice_client and self.player.voice_client.is_connected():
            await self.player.voice_client.disconnect()

def _extract_from_extractor(extractor: yt_dlp.YoutubeDL, search_query: str) -> dict:
    data = extractor.extract_info(search_query, download=False)
    if "entries" in data:
        entries = [e for e in data["entries"] if e]
        if not entries:
            raise RuntimeError("Ничего не найдено по запросу.")
        return entries[0]
    return data

# Клиенты YouTube, которые обходят проверку "Sign in to confirm you're not a bot"
# на IP дата-центров, где основной клиент блокируется даже с cookies.
YOUTUBE_ALT_CLIENTS = ["android_vr", "tv_simply", "web_embedded"]

# Публичные Invidious-инстансы: отдают прямые ссылки на аудио YouTube со своих IP,
# поэтому работают, когда YouTube блокирует IP хостинга ("not a bot").
# Первые два проверены с сервера Bothost, остальные — резерв.
INVIDIOUS_INSTANCES = [
    "https://yt.chocolatemoo53.com",
    "https://invidious.darkness.services",
    "https://inv.nadeko.net",
    "https://invidious.nerdvpn.de",
    "https://invidious.materialio.us",
    "https://invidious.private.coffee",
    "https://yewtu.be",
]

_HTTP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)

def _http_get_json(url: str, timeout: float = 8.0):
    req = urllib.request.Request(url, headers={"User-Agent": _HTTP_UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))

def _youtube_video_id(value: str) -> str | None:
    """Достаёт 11-символьный ID видео из ссылки YouTube (youtu.be, watch, shorts, embed, live, music)."""
    value = value.strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", value):
        return value
    m = re.search(
        r"(?:youtu\.be/|youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|embed/|live/|v/))([A-Za-z0-9_-]{11})",
        value,
    )
    return m.group(1) if m else None

def _pick_invidious_audio(formats) -> list[str]:
    """Ссылки на аудио: сначала mp4/AAC (лучше всего для FFmpeg), затем остальные; выше битрейт — первым."""
    if not isinstance(formats, list):
        return []
    audio = [
        f for f in formats
        if isinstance(f, dict) and f.get("url") and str(f.get("type", "")).lower().startswith("audio")
    ]
    mp4 = [f for f in audio if "mp4" in str(f.get("type", "")).lower()]
    other = [f for f in audio if f not in mp4]
    def bitrate(f: dict) -> int:
        try:
            return int(f.get("bitrate") or 0)
        except (TypeError, ValueError):
            return 0
    return [f["url"] for f in sorted(mp4, key=bitrate, reverse=True) + sorted(other, key=bitrate, reverse=True)]

def _stream_url_ok(url: str, timeout: float = 6.0) -> bool:
    """Быстрая проверка, что аудио-URL реально отдаёт байты с этого сервера."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": _HTTP_UA, "Range": "bytes=0-1023"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            chunk = resp.read(1024)
            return resp.status in (200, 206) and len(chunk) > 0
    except Exception:
        return False

def _invidious_track(data: dict, url: str, video_id: str) -> dict:
    try:
        duration = int(data.get("lengthSeconds") or 0)
    except (TypeError, ValueError):
        duration = 0
    return {
        "url": url,
        "webpage_url": f"https://www.youtube.com/watch?v={video_id}",
        "title": (data.get("title") or "").strip() or f"YouTube {video_id}",
        "duration": duration,
        "thumbnail": data.get("thumbnailUrl"),
        "uploader": data.get("author"),
        "extractor": "invidious",
    }

def _invidious_video(video_id: str, preferred_base: str | None = None) -> dict | None:
    """Достаёт аудиопоток YouTube через публичные Invidious-инстансы."""
    deadline = time.time() + 25.0
    bases = list(INVIDIOUS_INSTANCES)
    if preferred_base and preferred_base in bases:
        bases.remove(preferred_base)
        bases.insert(0, preferred_base)
    fields = "title,lengthSeconds,author,adaptiveFormats,formatStreams,thumbnailUrl"
    for base in bases:
        if time.time() > deadline:
            break
        try:
            data = _http_get_json(f"{base}/api/v1/videos/{video_id}?fields={fields}", timeout=8)
        except Exception as exc:
            print(f"[invidious] {base}: {type(exc).__name__}: {str(exc)[:120]}")
            continue
        if not isinstance(data, dict) or data.get("error"):
            err = data.get("error") if isinstance(data, dict) else data
            print(f"[invidious] {base}: {str(err)[:120]}")
            continue
        urls = _pick_invidious_audio(data.get("adaptiveFormats")) + _pick_invidious_audio(data.get("formatStreams"))
        for url in urls[:3]:
            if _stream_url_ok(url):
                print(f"[invidious] {base}: аудио получено ({data.get('title', '')[:60]})")
                return _invidious_track(data, url, video_id)
        # Прямые ссылки не отдались с этого IP — пробуем проксирование через сам инстанс.
        try:
            proxied = _http_get_json(
                f"{base}/api/v1/videos/{video_id}?local=true&fields={fields}", timeout=8
            )
            urls2 = _pick_invidious_audio(proxied.get("adaptiveFormats")) + _pick_invidious_audio(proxied.get("formatStreams"))
            for url in urls2[:3]:
                if _stream_url_ok(url):
                    print(f"[invidious] {base} (local): аудио получено ({proxied.get('title', '')[:60]})")
                    return _invidious_track(proxied, url, video_id)
        except Exception as exc:
            print(f"[invidious] {base} (local): {type(exc).__name__}: {str(exc)[:120]}")
        print(f"[invidious] {base}: аудио-ссылки не отдались")
    return None

def _invidious_search(search_query: str) -> dict | None:
    """Ищет видео на YouTube через Invidious и возвращает первый результат с рабочим аудиопотоком."""
    q = urllib.parse.quote(search_query, safe="")
    fields = "videoId,title,lengthSeconds,author"
    deadline = time.time() + 25.0
    for base in INVIDIOUS_INSTANCES:
        if time.time() > deadline:
            break
        try:
            items = _http_get_json(f"{base}/api/v1/search?q={q}&type=video&fields={fields}", timeout=8)
        except Exception as exc:
            print(f"[invidious-search] {base}: {type(exc).__name__}: {str(exc)[:120]}")
            continue
        if not isinstance(items, list):
            continue
        for item in items[:3]:
            vid = item.get("videoId") if isinstance(item, dict) else None
            if not vid:
                continue
            track = _invidious_video(vid, preferred_base=base)
            if track is not None:
                return track
    return None

def _extract_youtube_via_invidious(query: str) -> dict | None:
    q = query.strip()
    if q.startswith("ytsearch"):
        text = re.sub(r"^ytsearch\d*:", "", q).strip()
        return _invidious_search(text) if text else None
    video_id = _youtube_video_id(q)
    if video_id:
        return _invidious_video(video_id)
    return None

def _extract_youtube(query: str) -> dict:
    """Извлекает YouTube-данные: yt-dlp (с cookies) → Invidious → альтернативные player_client."""
    last_exc: Exception
    try:
        return _extract_from_extractor(ytdl, query)
    except Exception as exc:
        last_exc = exc
    # Резерв: публичные Invidious-инстансы (работают, когда YouTube блокирует IP хостинга).
    inv = _extract_youtube_via_invidious(query)
    if inv is not None:
        print(f"[youtube] yt-dlp не сработал, играем через Invidious: {str(inv.get('title', ''))[:70]}")
        return inv
    for client in YOUTUBE_ALT_CLIENTS:
        opts = _yt_dlp_base_options()
        opts["default_search"] = "ytsearch"
        opts["extractor_args"] = {"youtube": {"player_client": [client]}}
        try:
            return _extract_from_extractor(yt_dlp.YoutubeDL(opts), query)
        except Exception as exc2:
            last_exc = exc2
            continue
    raise last_exc

def _is_preview_url(url: str) -> bool:
    """SoundCloud-превью (30 сек, DRM) нельзя играть как полноценный трек."""
    return "cf-preview-media.sndcdn.com" in url or "/preview/" in url

def _clean_search_text(text: str) -> str:
    """Убирает ссылки, хэштеги, эмодзи и лишнюю пунктуацию из поискового запроса."""
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"#[\w\u0400-\u04FF]+", " ", text)
    text = re.sub(r"[^\w\s\-'&+.,!?()/]", " ", text, flags=re.UNICODE)
    text = re.sub(r"\s+", " ", text)
    return text.strip(" -–—|")

def _search_query_variants(*texts: str, limit: int = 4) -> list[str]:
    """Варианты запроса: как есть, без хэштегов, без скобок, без префикса «Артист - », первые слова."""
    out: list[str] = []
    seen: set[str] = set()
    def add(value: str) -> None:
        value = re.sub(r"\s+", " ", value).strip(" -–—|")
        key = value.lower()
        if len(value) >= 2 and key not in seen:
            seen.add(key)
            out.append(value)
    for text in texts:
        if not text:
            continue
        add(text)
        cleaned = _clean_search_text(text)
        add(cleaned)
        add(re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", cleaned))
        if " - " in cleaned:
            add(cleaned.split(" - ", 1)[1])
        words = cleaned.split()
        if len(words) > 6:
            add(" ".join(words[:6]))
    return out[:limit]

def _url_fallback_queries(url: str) -> list[str]:
    meta = _lookup_oembed(url)
    texts: list[str] = []
    if meta:
        title, author = meta
        texts.append(title)
        if " - " in title:
            texts.append(title.split(" - ", 1)[1])
        if author:
            texts.append(f"{title} {author}")
    texts.append(_search_text_from_url(url))
    return _search_query_variants(*texts, limit=6)

_STOP_WORDS = {"feat", "ft", "prod", "the", "and", "official", "video", "audio", "lyrics", "lyric", "music", "clip"}

def _entry_matches_query(title: str, query: str) -> bool:
    """Проверяет, что результат SoundCloud действительно похож на запрошенный трек."""
    tokens = [t.lower() for t in re.findall(r"\w+", _clean_search_text(query), flags=re.UNICODE)]
    tokens = [t for t in tokens if len(t) >= 2 and t not in _STOP_WORDS]
    if not tokens:
        return True
    low = (title or "").lower()
    matched = [t for t in tokens if t in low]
    if not matched:
        return False
    longest = max(tokens, key=len)
    if len(longest) >= 4 and longest not in low:
        return False
    return len(matched) / len(tokens) >= 0.5

def _extract_soundcloud_search(search_query: str, require_match: bool = False) -> dict | None:
    """Ищет на SoundCloud до 8 треков и возвращает первый полноценный (не DRM-превью)."""
    data = sc_search_ytdl.extract_info(f"scsearch8:{search_query}", download=False)
    if not isinstance(data, dict):
        return None
    entries = list(data.get("entries") or [])
    if not entries and data.get("url"):
        entries = [data]
    for entry in entries:
        if not entry:
            continue
        stream = str(entry.get("url") or "")
        if not stream or _is_preview_url(stream):
            continue
        if require_match and not _entry_matches_query(str(entry.get("title") or ""), search_query):
            continue
        return entry
    return None

def _extract_soundcloud_fallback(query: str, search_query: str) -> dict | None:
    meta = _lookup_oembed(query) if query.startswith(("http://", "https://")) else None
    texts: list[str] = []
    if meta:
        texts.append(meta[0])
        if meta[1]:
            texts.append(f"{meta[0]} {meta[1]}")
    texts.append(re.sub(r"^(ytsearch|scsearch):", "", search_query).strip())
    for candidate in _search_query_variants(*texts):
        try:
            entry = _extract_soundcloud_search(candidate, require_match=bool(meta))
        except Exception:
            continue
        if entry is not None:
            return entry
    return None

def _search_text_from_url(url: str) -> str:
    """Пытается получить читаемое название из URL для резервного поиска."""
    try:
        parts = urllib.parse.urlsplit(url)
        tail = Path(urllib.parse.unquote(parts.path.rstrip("/")).split("/")[-1]).stem
        tail = re.sub(r"[-_+]+", " ", tail)
        tail = re.sub(r"\b(track|audio|music|watch|video)\b", " ", tail, flags=re.I)
        return re.sub(r"\s+", " ", tail).strip()
    except Exception:
        return ""

async def fetch_track(query: str, requested_by: str, loop: asyncio.AbstractEventLoop) -> Track:
    resolved = await loop.run_in_executor(None, lambda: resolve_spotify_query(query))
    is_url = resolved.startswith(("http://", "https://"))
    data = None
    original_error: Exception | None = None
    source = ""

    async def attempt(label: str, fn) -> dict | None:
        nonlocal original_error
        try:
            result = await loop.run_in_executor(None, fn)
        except Exception as exc:
            if original_error is None:
                original_error = exc
            first_line = str(exc).splitlines()[0] if str(exc) else repr(exc)
            print(f"[fetch] {label} не сработал: {first_line[:220]}")
            return None
        if isinstance(result, dict) and result.get("url"):
            return result
        return None

    # 1) Прямая ссылка: SoundCloud или всё остальное (YouTube и т.п.).
    if is_url and ("soundcloud.com" in resolved or "snd.sc" in resolved):
        data = await attempt("soundcloud:url", lambda: _extract_from_extractor(sc_ytdl, resolved))
        source = "SoundCloud (ссылка)"
        if data is not None and _is_preview_url(str(data.get("url") or "")):
            print("[fetch] SoundCloud вернул только 30-сек превью — ищем полную версию")
            data = None
    elif is_url:
        data = await attempt("url", lambda: _extract_youtube(resolved))
        source = "ссылка"

    # 2) Текстовый поиск: сначала YouTube (с cookies/обходными клиентами), затем SoundCloud.
    elif resolved.startswith("scsearch:"):
        data = await attempt("scsearch", lambda: _extract_soundcloud_search(re.sub(r"^scsearch:", "", resolved)))
        source = "SoundCloud"
    elif resolved.startswith("ytsearch:"):
        data = await attempt("ytsearch", lambda: _extract_youtube(resolved))
        source = "YouTube"
        if data is None:
            data = await attempt("scsearch", lambda: _extract_soundcloud_search(re.sub(r"^ytsearch:", "", resolved)))
            source = "SoundCloud"
    else:
        data = await attempt("ytsearch", lambda: _extract_youtube(f"ytsearch:{resolved}"))
        source = "YouTube"
        if data is None:
            data = await attempt("scsearch", lambda: _extract_soundcloud_search(resolved))
            source = "SoundCloud"

    # 3) Резерв для ссылок: ищем по названию (oEmbed) на SoundCloud, затем на YouTube.
    if data is None and is_url:
        for candidate in _url_fallback_queries(resolved)[:6]:
            data = await attempt(
                f"scsearch:{candidate[:50]}",
                lambda c=candidate: _extract_soundcloud_search(c, require_match=True),
            )
            if data is not None:
                source = "SoundCloud (по названию)"
                break
        if data is None:
            title = _lookup_title_fallback(resolved)
            if title:
                data = await attempt("ytsearch:title", lambda: _extract_youtube(f"ytsearch:{title}"))
                if data is not None:
                    source = "YouTube (по названию)"

    # 4) Резерв для текстовых запросов, если и YouTube, и SoundCloud не нашли с первого раза.
    if data is None and not is_url:
        raw_text = re.sub(r"^(ytsearch|scsearch):", "", resolved).strip()
        for candidate in _search_query_variants(raw_text)[:3]:
            if candidate.lower() == raw_text.lower():
                continue
            data = await attempt(f"scsearch:{candidate[:50]}", lambda c=candidate: _extract_soundcloud_search(c))
            if data is not None:
                source = "SoundCloud (по названию)"
                break

    # 5) Прямые аудиофайлы можно передать FFmpeg без извлечения через yt-dlp.
    if data is None and is_url and re.search(
        r"\.(mp3|m4a|aac|ogg|opus|wav|flac|mp4|webm)(?:$|[?#])", resolved, re.I
    ):
        data = {
            "url": resolved,
            "webpage_url": resolved,
            "title": Path(urllib.parse.urlsplit(resolved).path).name or "Прямой аудиопоток",
        }
        source = "прямой файл"

    if data is None:
        if original_error:
            raise RuntimeError(
                "Не удалось получить аудио ни из SoundCloud, ни из YouTube. "
                "YouTube на хостинге может требовать проверку, а SoundCloud не вернул поток. "
                f"Подробность: {original_error}"
            ) from original_error
        raise RuntimeError("Не удалось найти аудиопоток по этому запросу.")

    stream_url = data.get("url")
    if not stream_url:
        raise RuntimeError("Источник не вернул прямую ссылку на аудиопоток.")
    print(f"[fetch] Источник: {source or 'неизвестно'} | {str(data.get('title') or query)[:80]}")

    raw_dur = data.get("duration")
    dur_sec = int(raw_dur) if isinstance(raw_dur, (int, float)) and raw_dur > 0 else None
    wp_url = data.get("webpage_url")
    return Track(
        title=data.get("title") or query,
        stream_url=stream_url,
        webpage_url=wp_url,
        thumbnail_url=extract_thumbnail_url(data),
        duration_sec=dur_sec,
        duration_str=format_clock(dur_sec) if dur_sec else "LIVE / ∞",
        requested_by=requested_by,
        query_or_url=wp_url or resolved,
    )

intents = discord.Intents.default()
intents.voice_states = True
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)
players: dict[int, GuildMusicPlayer] = {}

def get_player(guild_id: int) -> GuildMusicPlayer:
    if guild_id not in players:
        players[guild_id] = GuildMusicPlayer(bot=bot, guild_id=guild_id)
    return players[guild_id]

async def connect_to_user_voice(member: discord.Member, guild_voice_client: discord.VoiceClient | None, player: GuildMusicPlayer) -> tuple[discord.VoiceClient | None, str | None]:
    if not member.voice or not member.voice.channel:
        return None, "Сначала зайди в голосовой канал."
    ch = member.voice.channel
    vc = guild_voice_client or (ch.guild.voice_client if ch.guild else None)
    try:
        if vc is not None:
            if vc.is_connected():
                if vc.channel != ch:
                    await vc.move_to(ch)
            else:
                await vc.disconnect(force=True)
                vc = await ch.connect(reconnect=True)
        else:
            vc = await ch.connect(reconnect=True)
    except discord.ClientException as exc:
        if "Already connected" in str(exc) and ch.guild:
            vc = ch.guild.voice_client
            if vc and vc.is_connected() and vc.channel != ch:
                await vc.move_to(ch)
        else:
            return None, f"Ошибка голосового подключения: {exc}"
    except Exception as exc:
        return None, f"Не удалось подключиться к голосовому каналу: {exc}"
    player.voice_client = vc
    return vc, None

async def send_fresh_panel(player: GuildMusicPlayer, channel: discord.abc.Messageable, user_id: int | None = None, status_note: str | None = None) -> None:
    if player.panel_message is not None:
        try:
            await player.panel_message.delete()
        except discord.HTTPException:
            pass
    embed, file = player._build_panel_payload(user_id=user_id, status_note=status_note)
    player.panel_message = await (channel.send(embed=embed, file=file, view=PlayerMainView(player)) if file else channel.send(embed=embed, view=PlayerMainView(player)))

async def enqueue_and_start(guild: discord.Guild, channel_for_panel: discord.abc.Messageable, member: discord.Member, guild_voice_client: discord.VoiceClient | None, query: str) -> str:
    player = get_player(guild.id)
    vc, err = await connect_to_user_voice(member, guild_voice_client, player)
    if err or vc is None:
        return err or "Не удалось подключиться к голосовому каналу."
    track = await fetch_track(query, requested_by=member.display_name, loop=bot.loop)
    player.queue.append(track)
    panel_channel = getattr(player.panel_message, "channel", None) if player.panel_message is not None else None
    if panel_channel is not None:
        try:
            await player.panel_message.fetch()
        except discord.HTTPException:
            # Сообщение удалено — сбрасываем ссылку, чтобы панель создана заново.
            player.panel_message = None
            panel_channel = None
    need_new = (
        player.panel_message is None
        or panel_channel is None
        or getattr(panel_channel, "id", None) != getattr(channel_for_panel, "id", None)
        or get_banner_path(guild.id) is not None
    )
    if need_new:
        await send_fresh_panel(player, channel_for_panel, user_id=member.id, status_note=f"Добавлено: {track.title}")
    else:
        await player.refresh_panel(status_note=f"Добавлено: {track.title}", user_id=member.id)
    if vc.is_connected() and not vc.is_playing() and not vc.is_paused():
        await player.play_next()
        return f"Запущен трек: **{track.title}**" if player.current else f"Не удалось запустить трек **{track.title}** (проверь логи бота)."
    return f"Добавлено в очередь (#{len(player.queue)}): **{track.title}**"

@bot.check
async def global_prefix_role_check(ctx: commands.Context) -> bool:
    if ctx.guild is None:
        return False
    if not has_allowed_role(ctx.author):
        await ctx.send(NO_ROLE_MESSAGE)
        return False
    return True

@bot.event
async def on_ready() -> None:
    try:
        synced = await bot.tree.sync()
        print(f"Синхронизировано слэш-команд: {len(synced)}")
    except Exception as exc:
        print(f"Ошибка синхронизации слэш-команд: {exc}")
    print(f"Бот запущен как {bot.user} (ID: {bot.user.id})")

@bot.tree.command(name="play", description="Включить музыку по ссылке или названию с поддерживаемых сайтов")
@app_commands.describe(query="Название трека или ссылка")
async def slash_play(interaction: discord.Interaction, query: str) -> None:
    if not has_allowed_role(interaction.user):
        await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
        return
    if not interaction.guild or not isinstance(interaction.user, discord.Member) or not interaction.channel:
        await interaction.response.send_message("Команда работает только на сервере.", ephemeral=True)
        return
    try:
        await interaction.response.defer()
    except discord.NotFound:
        return
    try:
        await interaction.followup.send(await enqueue_and_start(interaction.guild, interaction.channel, interaction.user, interaction.guild.voice_client, query))
    except Exception as exc:
        try:
            await interaction.followup.send(f"Ошибка при получении трека: {exc}")
        except discord.NotFound:
            pass

@bot.tree.command(name="setbanner", description="Установить баннер с компьютера (например: banner.png)")
@app_commands.describe(path="Имя файла в папке бота или путь к картинке на ПК")
async def slash_setbanner(interaction: discord.Interaction, path: str) -> None:
    if not has_allowed_role(interaction.user):
        await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
        return
    if not interaction.guild:
        await interaction.response.send_message("Команда работает только на сервере.", ephemeral=True)
        return
    p = Path(path)
    if not p.is_absolute():
        p = BASE_DIR / p
    if not p.exists() or not p.is_file():
        await interaction.response.send_message(f"Файл не найден: `{path}`", ephemeral=True)
        return
    set_guild_banner(interaction.guild.id, path)
    if interaction.channel:
        await send_fresh_panel(get_player(interaction.guild.id), interaction.channel, user_id=interaction.user.id, status_note=f"Баннер: {p.name}")
    await interaction.response.send_message(f"Баннер установлен: `{p.name}`.", ephemeral=True)

@bot.tree.command(name="clearbanner", description="Убрать баннер с панели плеера")
async def slash_clearbanner(interaction: discord.Interaction) -> None:
    if not has_allowed_role(interaction.user):
        await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
        return
    if not interaction.guild:
        await interaction.response.send_message("Команда работает только на сервере.", ephemeral=True)
        return
    set_guild_banner(interaction.guild.id, None)
    await get_player(interaction.guild.id).refresh_panel("Баннер отключён.", user_id=interaction.user.id)
    await interaction.response.send_message("Баннер отключён.", ephemeral=True)

@bot.tree.command(name="volume", description="Установить громкость в процентах (0 - 150)")
@app_commands.describe(percent="Громкость в процентах, например 25")
async def slash_volume(interaction: discord.Interaction, percent: int) -> None:
    if not has_allowed_role(interaction.user):
        await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
        return
    if not interaction.guild:
        await interaction.response.send_message("Команда работает только на сервере.", ephemeral=True)
        return
    v = get_player(interaction.guild.id).set_volume(percent / 100.0)
    await get_player(interaction.guild.id).refresh_panel(user_id=interaction.user.id)
    await interaction.response.send_message(f"Громкость установлена на **{int(round(v * 100))}%**.")

@bot.tree.command(name="save", description="Сохранить текущий трек в сохранёнки")
async def slash_save(interaction: discord.Interaction) -> None:
    if not has_allowed_role(interaction.user):
        await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
        return
    if not interaction.guild:
        await interaction.response.send_message("Команда работает только на сервере.", ephemeral=True)
        return
    p = get_player(interaction.guild.id)
    target = p.current or p.last_track
    if not target:
        await interaction.response.send_message("Нет трека для сохранения.", ephemeral=True)
        return
    saves = load_saved_tracks()
    ul = saves.setdefault(str(interaction.user.id), [])
    if any(x.get("query_or_url") == target.query_or_url for x in ul):
        await interaction.response.send_message(f"**{target.title}** уже в сохранёнках.", ephemeral=True)
        return
    ul.append({"title": target.title, "duration_str": target.duration_str, "query_or_url": target.query_or_url})
    save_saved_tracks(saves)
    await p.refresh_panel(user_id=interaction.user.id)
    await interaction.response.send_message(f"Сохранено (#{len(ul)}): **{target.title}**.")

@bot.tree.command(name="saved", description="Показать список сохранённых треков")
async def slash_saved(interaction: discord.Interaction) -> None:
    if not has_allowed_role(interaction.user):
        await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
        return
    ul = load_saved_tracks().get(str(interaction.user.id), [])
    if not ul:
        await interaction.response.send_message("Сохранённых треков пока нет.", ephemeral=True)
        return
    emb = discord.Embed(title=f"💾 Сохранёнки — {interaction.user.display_name}", description="\n".join(f"`{i}.` {it['title']} (`{it.get('duration_str', '--:--')}`)" for i, it in enumerate(ul[:20], start=1)), color=discord.Color.from_rgb(88, 101, 242))
    emb.set_footer(text="Включить: /playsaved <номер> | Удалить: /delsaved <номер>")
    await interaction.response.send_message(embed=emb)

@bot.tree.command(name="playsaved", description="Включить трек из сохранёнок по номеру")
@app_commands.describe(index="Номер трека из /saved")
async def slash_playsaved(interaction: discord.Interaction, index: int) -> None:
    if not has_allowed_role(interaction.user):
        await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
        return
    if not interaction.guild or not isinstance(interaction.user, discord.Member) or not interaction.channel:
        await interaction.response.send_message("Команда работает только на сервере.", ephemeral=True)
        return
    ul = load_saved_tracks().get(str(interaction.user.id), [])
    if index < 1 or index > len(ul):
        await interaction.response.send_message(f"Укажи номер от `1` до `{len(ul)}`.", ephemeral=True)
        return
    try:
        await interaction.response.defer()
    except discord.NotFound:
        return
    try:
        await interaction.followup.send(await enqueue_and_start(interaction.guild, interaction.channel, interaction.user, interaction.guild.voice_client, ul[index - 1]["query_or_url"]))
    except Exception as exc:
        try:
            await interaction.followup.send(f"Ошибка при запуске: {exc}")
        except discord.NotFound:
            pass

@bot.tree.command(name="delsaved", description="Удалить трек из сохранёнок по номеру")
@app_commands.describe(index="Номер трека из /saved")
async def slash_delsaved(interaction: discord.Interaction, index: int) -> None:
    if not has_allowed_role(interaction.user):
        await interaction.response.send_message(NO_ROLE_MESSAGE, ephemeral=True)
        return
    saves = load_saved_tracks()
    ul = saves.get(str(interaction.user.id), [])
    if index < 1 or index > len(ul):
        await interaction.response.send_message(f"Укажи номер от `1` до `{len(ul)}`.", ephemeral=True)
        return
    removed = ul.pop(index - 1)
    save_saved_tracks(saves)
    if interaction.guild:
        await get_player(interaction.guild.id).refresh_panel(user_id=interaction.user.id)
    await interaction.response.send_message(f"Удалено из сохранёнок: **{removed['title']}**.")

@bot.command(name="play", aliases=["p"])
async def play_cmd(ctx: commands.Context, *, query: str) -> None:
    if not ctx.guild or not isinstance(ctx.author, discord.Member):
        return
    st = await ctx.send(f"Ищу трек: `{query}`...")
    try:
        await st.edit(content=await enqueue_and_start(ctx.guild, ctx.channel, ctx.author, ctx.voice_client, query))
    except Exception as exc:
        await st.edit(content=f"Ошибка при поиске трека: {exc}")

@play_cmd.error
async def play_cmd_error(ctx: commands.Context, error: commands.CommandError) -> None:
    if isinstance(error, commands.MissingRequiredArgument):
        await ctx.send("Укажи название или ссылку: `!play название трека`.")
    else:
        print(f"[command:play] Ошибка: {error!r}")
        await ctx.send(f"Не удалось выполнить команду: {error}")

@bot.command(name="setbanner")
async def setbanner_cmd(ctx: commands.Context, *, path: str) -> None:
    if not ctx.guild:
        return
    p = Path(path)
    if not p.is_absolute():
        p = BASE_DIR / p
    if not p.exists() or not p.is_file():
        await ctx.send(f"Файл не найден: `{path}`")
        return
    set_guild_banner(ctx.guild.id, path)
    await send_fresh_panel(get_player(ctx.guild.id), ctx.channel, user_id=ctx.author.id, status_note=f"Баннер: {p.name}")
    await ctx.send(f"Баннер установлен: `{p.name}`.")

@bot.command(name="clearbanner")
async def clearbanner_cmd(ctx: commands.Context) -> None:
    if not ctx.guild:
        return
    set_guild_banner(ctx.guild.id, None)
    await get_player(ctx.guild.id).refresh_panel("Баннер отключён.", user_id=ctx.author.id)
    await ctx.send("Баннер отключён.")

@bot.command(name="delsaved")
async def delsaved_cmd(ctx: commands.Context, index: int) -> None:
    saves = load_saved_tracks()
    ul = saves.get(str(ctx.author.id), [])
    if index < 1 or index > len(ul):
        await ctx.send(f"Укажи номер от `1` до `{len(ul)}`.")
        return
    removed = ul.pop(index - 1)
    save_saved_tracks(saves)
    if ctx.guild:
        await get_player(ctx.guild.id).refresh_panel(user_id=ctx.author.id)
    await ctx.send(f"Удалено из сохранёнок: **{removed['title']}**.")

@bot.command(name="saved", aliases=["favs"])
async def saved_cmd(ctx: commands.Context) -> None:
    ul = load_saved_tracks().get(str(ctx.author.id), [])
    if not ul:
        await ctx.send("У тебя пока нет сохранённых треков.")
        return
    emb = discord.Embed(title=f"💾 Сохранёнки — {ctx.author.display_name}", description="\n".join(f"`{i}.` {it['title']} (`{it.get('duration_str', '--:--')}`)" for i, it in enumerate(ul[:20], start=1)), color=discord.Color.from_rgb(88, 101, 242))
    emb.set_footer(text="Включить: !playsaved <номер> | Удалить: !delsaved <номер>")
    await ctx.send(embed=emb)

@bot.command(name="playsaved", aliases=["ps"])
async def playsaved_cmd(ctx: commands.Context, index: int) -> None:
    ul = load_saved_tracks().get(str(ctx.author.id), [])
    if index < 1 or index > len(ul):
        await ctx.send(f"Укажи номер от `1` до `{len(ul)}`.")
        return
    await play_cmd(ctx, query=ul[index - 1]["query_or_url"])

if __name__ == "__main__":
    bot.run(load_token())