#!/usr/bin/env python3
"""
Groovetty — a music player for the terminal.

Uses mpv as the audio engine (controlled over IPC), mutagen to read
metadata, Pillow to draw the cover art and numpy + ffmpeg for the
real-time spectrum analyzer.

Usage:
    groovetty [--mini] [file_or_folder ...]

    --mini, -m   compact mode: no library, just the current track
"""
from __future__ import annotations

import argparse
import base64
import itertools
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import Future
from dataclasses import dataclass, fields
from io import BytesIO
from datetime import datetime
from pathlib import Path

import numpy as np
from mutagen import File as MutagenFile
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter
from rich.table import Table
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Button, DataTable, Footer, Input, Static

APP_NAME = "GROOVETTY"
VERSION = "1.0"

AUDIO_EXT = {
    ".mp3", ".flac", ".ogg", ".oga", ".opus", ".m4a", ".mp4", ".aac", ".wav",
    ".wma", ".aiff", ".aif", ".ape", ".wv", ".mka", ".alac",
}

# Palette
BG = "#0b0e14"
PANEL = "#0f131b"
BORDER = "#232b3b"
TEXT = "#c8d0e0"
MUTED = "#6b7689"
ACCENT = "#7aa2f7"
ACCENT2 = "#bb9af7"
GREEN = "#9ece6a"
WARM = "#e0af68"
RED = "#f7768e"
CYAN = "#7dcfff"

SPECTRUM_STOPS = [(0x2a, 0xc3, 0xde), (0x7a, 0xa2, 0xf7), (0xbb, 0x9a, 0xf7), (0xf7, 0x76, 0x8e)]


# ──────────────────────────────────────────────────────────────────────────────
# Utilities
# ──────────────────────────────────────────────────────────────────────────────
def fmt_time(sec: float | None) -> str:
    if sec is None or sec < 0 or sec != sec:
        return "--:--"
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def fmt_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} TB"


def lerp_color(stops: list[tuple[int, int, int]], t: float) -> str:
    t = min(max(t, 0.0), 1.0) * (len(stops) - 1)
    i = min(int(t), len(stops) - 2)
    f = t - i
    a, b = stops[i], stops[i + 1]
    r, g, bl = (round(a[k] + (b[k] - a[k]) * f) for k in range(3))
    return f"#{r:02x}{g:02x}{bl:02x}"


STATE_FILE = (Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
              / "groovetty" / "playlist.json")


def load_saved_list() -> dict | None:
    """The list from the last session: {"tracks": [Track…], "current": index or None}.

    Files that no longer exist are left out. None when nothing was saved yet."""
    try:
        data = json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return None
    names = {f.name for f in fields(Track)}
    tracks, current = [], None
    for k, d in enumerate(data.get("tracks", [])):
        try:
            d = {key: v for key, v in d.items() if key in names}
            d["path"] = Path(d["path"]) if d.get("path") else None
            t = Track(**d)
        except (TypeError, ValueError, AttributeError):
            continue
        if t.path is not None and not t.path.is_file():
            continue
        if k == data.get("current"):
            current = len(tracks)
        tracks.append(t)
    return {"tracks": tracks, "current": current}


def save_list(tracks: list[Track], current: int | None) -> None:
    items = []
    for t in tracks:
        d = {f.name: getattr(t, f.name) for f in fields(Track)}
        d["path"] = str(t.path) if t.path else None
        items.append(d)
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": 1, "current": current, "tracks": items}))
        os.replace(tmp, STATE_FILE)
    except OSError:
        pass


def default_music_dir() -> Path:
    try:
        out = subprocess.run(["xdg-user-dir", "MUSIC"], capture_output=True, text=True, timeout=2)
        p = Path(out.stdout.strip())
        if out.returncode == 0 and p.is_dir() and p != Path.home():
            return p
    except (OSError, subprocess.SubprocessError):
        pass
    for name in ("Music", "Música"):
        p = Path.home() / name
        if p.is_dir():
            return p
    return Path.cwd()


# ──────────────────────────────────────────────────────────────────────────────
# mpv IPC client
# ──────────────────────────────────────────────────────────────────────────────
class MPV:
    """Controls an mpv process through its JSON IPC socket."""

    def __init__(self, on_event=None):
        self.on_event = on_event
        self.sock_path = os.path.join(tempfile.gettempdir(), f"groovetty-{os.getpid()}.sock")
        if os.path.exists(self.sock_path):
            os.unlink(self.sock_path)
        self.proc = subprocess.Popen(
            [
                "mpv", "--idle=yes", "--no-video", "--no-terminal", "--audio-display=no",
                "--volume=70", "--gapless-audio=weak", "--keep-open=no", "--ytdl=no",
                f"--input-ipc-server={self.sock_path}",
                *([f"--ao={os.environ['GROOVETTY_AO']}"] if os.environ.get("GROOVETTY_AO") else []),
            ],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        for _ in range(200):
            try:
                self.sock.connect(self.sock_path)
                break
            except OSError:
                if self.proc.poll() is not None:
                    raise RuntimeError("mpv exited unexpectedly")
                time.sleep(0.025)
        else:
            raise RuntimeError("Could not connect to mpv")
        self._ids = itertools.count(1)
        self._pending: dict[int, Future] = {}
        self._lock = threading.Lock()
        self._alive = True
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self) -> None:
        buf = b""
        while self._alive:
            try:
                data = self.sock.recv(65536)
            except OSError:
                break
            if not data:
                break
            buf += data
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                rid = msg.get("request_id")
                if rid and rid in self._pending:
                    self._pending.pop(rid).set_result(msg)
                elif "event" in msg and self.on_event:
                    try:
                        self.on_event(msg)
                    except Exception:
                        pass
        self._alive = False

    def command(self, *args, timeout: float = 1.0):
        if not self._alive:
            return None
        rid = next(self._ids)
        fut: Future = Future()
        self._pending[rid] = fut
        payload = json.dumps({"command": list(args), "request_id": rid}).encode() + b"\n"
        try:
            with self._lock:
                self.sock.sendall(payload)
            msg = fut.result(timeout)
        except Exception:
            self._pending.pop(rid, None)
            return None
        return msg.get("data") if msg.get("error") == "success" else None

    def get(self, prop):
        return self.command("get_property", prop)

    def set(self, prop, value):
        return self.command("set_property", prop, value)

    def observe(self, *props):
        for i, p in enumerate(props, 1):
            self.command("observe_property", i, p)

    def close(self) -> None:
        try:
            self.command("quit", timeout=0.3)
        except Exception:
            pass
        self._alive = False
        try:
            self.sock.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        if os.path.exists(self.sock_path):
            try:
                os.unlink(self.sock_path)
            except OSError:
                pass


# ──────────────────────────────────────────────────────────────────────────────
# Metadata
# ──────────────────────────────────────────────────────────────────────────────
CODEC_NAMES = {
    "MP3": "MP3", "EasyMP3": "MP3", "FLAC": "FLAC", "OggVorbis": "Ogg Vorbis",
    "OggOpus": "Opus", "OggFLAC": "Ogg FLAC", "MP4": "AAC", "EasyMP4": "AAC",
    "WAVE": "WAV (PCM)", "AIFF": "AIFF", "ASF": "WMA", "WavPack": "WavPack",
    "MonkeysAudio": "Monkey's Audio", "AAC": "AAC",
}


@dataclass
class Track:
    path: Path | None
    title: str
    artist: str
    album: str
    year: str
    genre: str
    track_no: str
    duration: float
    bitrate: int
    sample_rate: int
    channels: int
    bits: int | None
    codec: str
    bitrate_mode: str
    size: int
    url: str | None = None      # web page of an online track (YouTube, Bandcamp…)
    source: str = ""            # "YouTube", "Bandcamp"…
    thumb: str | None = None    # cover image URL

    @property
    def search_blob(self) -> str:
        name = self.path.name if self.path else self.source
        return f"{self.title} {self.artist} {self.album} {name}".lower()

    def update_from(self, other: "Track") -> None:
        """Fills in fields with the richer data of another Track."""
        for f in fields(self):
            v = getattr(other, f.name)
            if v not in (None, "", 0, 0.0):
                setattr(self, f.name, v)


def _first(tags, *keys) -> str:
    if not tags:
        return ""
    for k in keys:
        try:
            v = tags.get(k)
        except Exception:
            v = None
        if v:
            if isinstance(v, list):
                v = v[0]
            return str(v).strip()
    return ""


def read_track(path: Path) -> Track | None:
    try:
        audio = MutagenFile(path, easy=True)
    except Exception:
        audio = None
    if audio is None:
        try:
            st = path.stat()
        except OSError:
            return None
        return Track(path, path.stem, "", "", "", "", "", 0.0, 0, 0, 0, None,
                     path.suffix.lstrip(".").upper(), "", st.st_size)

    tags = audio.tags
    info = audio.info
    title = _first(tags, "title")
    artist = _first(tags, "artist", "albumartist", "performer")
    if not title:
        stem = path.stem.replace("_", " ")
        if " - " in stem and not artist:
            artist, title = (s.strip() for s in stem.split(" - ", 1))
        else:
            title = stem
    year = _first(tags, "date", "year", "originaldate")[:4]

    codec = CODEC_NAMES.get(type(audio).__name__, type(audio).__name__)
    if type(audio).__name__ in ("MP4", "EasyMP4"):
        desc = getattr(info, "codec_description", "") or getattr(info, "codec", "")
        codec = "ALAC" if "alac" in str(desc).lower() else "AAC"

    mode = ""
    bm = getattr(info, "bitrate_mode", None)
    if bm is not None:
        name = getattr(bm, "name", str(bm)).upper()
        mode = {"CBR": "CBR", "VBR": "VBR", "ABR": "ABR"}.get(name, "")

    return Track(
        path=path,
        title=title,
        artist=artist,
        album=_first(tags, "album"),
        year=year,
        genre=_first(tags, "genre"),
        track_no=_first(tags, "tracknumber"),
        duration=float(getattr(info, "length", 0.0) or 0.0),
        bitrate=int(getattr(info, "bitrate", 0) or 0),
        sample_rate=int(getattr(info, "sample_rate", 0) or 0),
        channels=int(getattr(info, "channels", 0) or 0),
        bits=getattr(info, "bits_per_sample", None),
        codec=codec,
        bitrate_mode=mode,
        size=path.stat().st_size,
    )


def read_cover(path: Path) -> Image.Image | None:
    data = None
    try:
        audio = MutagenFile(path)
    except Exception:
        audio = None
    if audio is not None:
        try:
            tags = audio.tags
            if hasattr(audio, "pictures") and audio.pictures:  # FLAC
                data = audio.pictures[0].data
            elif tags is not None and hasattr(tags, "getall"):  # ID3
                apic = tags.getall("APIC")
                if apic:
                    front = [a for a in apic if getattr(a, "type", 0) == 3]
                    data = (front or apic)[0].data
            if data is None and tags is not None and "covr" in tags:  # MP4
                data = bytes(tags["covr"][0])
            if data is None and tags is not None and "metadata_block_picture" in tags:  # Ogg
                from mutagen.flac import Picture
                data = Picture(base64.b64decode(tags["metadata_block_picture"][0])).data
        except Exception:
            data = None
    if data:
        try:
            from io import BytesIO
            return Image.open(BytesIO(data)).convert("RGB")
        except Exception:
            pass
    for name in ("cover", "folder", "front", "album", "Cover", "Folder", "Front", "AlbumArt"):
        for ext in (".jpg", ".jpeg", ".png", ".webp"):
            p = path.parent / f"{name}{ext}"
            if p.exists():
                try:
                    return Image.open(p).convert("RGB")
                except Exception:
                    pass
    return None


def placeholder_cover(size: int = 128) -> Image.Image:
    """Draws a vinyl record as the default cover art."""
    img = Image.new("RGB", (size, size), (15, 19, 27))
    d = ImageDraw.Draw(img)
    c = size / 2
    r = size * 0.47
    d.ellipse([c - r, c - r, c + r, c + r], fill=(18, 18, 22))
    for i in range(14):
        rr = r * (0.95 - i * 0.04)
        shade = 30 + (i % 2) * 10
        d.ellipse([c - rr, c - rr, c + rr, c + rr], outline=(shade, shade, shade + 6))
    lr = r * 0.34
    for i in range(int(lr), 0, -1):
        t = i / lr
        col = tuple(int(a + (b - a) * t) for a, b in zip((187, 154, 247), (122, 162, 247)))
        d.ellipse([c - i, c - i, c + i, c + i], fill=col)
    hr = r * 0.05
    d.ellipse([c - hr, c - hr, c + hr, c + hr], fill=(15, 19, 27))
    # highlight
    d.arc([c - r * 0.85, c - r * 0.85, c + r * 0.85, c + r * 0.85], 200, 250, fill=(90, 90, 105), width=2)
    return img


def _gradient(n: int, a: tuple, b: tuple, diagonal: bool = True) -> Image.Image:
    img = Image.new("RGB", (n, n))
    px = img.load()
    for y in range(n):
        for x in range(n):
            t = (x + y) / max(1, 2 * n - 2) if diagonal else y / max(1, n - 1)
            px[x, y] = tuple(round(a[k] + (b[k] - a[k]) * t) for k in range(3))
    return img


def cover_equalizer(n: int) -> Image.Image:
    """Pixel-perfect equalizer bars in the spectrum colors."""
    img = _gradient(n, (20, 25, 38), (34, 24, 56))
    px = img.load()
    nb = 5 if n <= 20 else 8
    bw = max(1, (n - 2 - (nb - 1)) // nb)
    total = nb * bw + (nb - 1)
    x0 = (n - total) // 2
    pattern = [0.45, 0.85, 0.6, 1.0, 0.7, 0.5, 0.9, 0.4]
    maxh = n - 4
    base = n - 3
    for k in range(nb):
        h = max(2, round(pattern[k % len(pattern)] * maxh))
        for dy in range(h):
            col = lerp_color(SPECTRUM_STOPS, dy / max(1, maxh - 1))
            rgb = tuple(int(col[i:i + 2], 16) for i in (1, 3, 5))
            for dx in range(bw):
                px[x0 + k * (bw + 1) + dx, base - dy] = rgb
    for x in range(1, n - 1):  # floor line
        px[x, n - 2] = (42, 51, 68)
    return img


def cover_note(n: int) -> Image.Image:
    """Beamed music notes over a purple-to-cyan gradient."""
    S = n * 8
    img = _gradient(S, (187, 154, 247), (42, 195, 222)).resize((S, S))
    d = ImageDraw.Draw(img)
    ink = (11, 14, 20)

    def head(cx, cy):
        rx, ry = S * 0.13, S * 0.095
        d.ellipse([cx - rx, cy - ry, cx + rx, cy + ry], fill=ink)

    h1, h2 = (S * 0.33, S * 0.74), (S * 0.71, S * 0.66)
    sw = S * 0.055
    s1x, s2x = h1[0] + S * 0.13 - sw, h2[0] + S * 0.13 - sw
    top1, top2 = S * 0.24, S * 0.16
    head(*h1)
    head(*h2)
    d.rectangle([s1x, top1, s1x + sw, h1[1]], fill=ink)
    d.rectangle([s2x, top2, s2x + sw, h2[1]], fill=ink)
    bh = S * 0.11
    d.polygon([(s1x, top1), (s2x + sw, top2), (s2x + sw, top2 + bh), (s1x, top1 + bh)], fill=ink)
    return img.resize((n, n), Image.LANCZOS)


def cover_cassette(n: int) -> Image.Image:
    """A cassette tape drawn as crisp pixel art on a 16-unit grid (no blur)."""
    k = max(1, n // 16)              # pixels per grid unit: 1 in Mini, 2 in the full player
    off = (n - 16 * k) // 2
    img = Image.new("RGB", (n, n), (17, 21, 29))
    px = img.load()

    def g(x0, y0, x1, y1, col):      # fill grid cells x0..x1, y0..y1 (inclusive)
        for y in range(y0 * k, (y1 + 1) * k):
            for x in range(x0 * k, (x1 + 1) * k):
                px[off + x, off + y] = col

    def dot(x, y, col):              # one real pixel (for the extra detail at k >= 2)
        px[off + x, off + y] = col

    body, light, shade = (122, 162, 247), (164, 192, 250), (92, 126, 206)
    label, stripe, ink = (230, 234, 242), (247, 118, 142), (128, 138, 160)
    window, reel = (11, 14, 20), (200, 208, 224)

    # shell with rounded corners, a light top edge and a darker bottom edge
    g(2, 2, 13, 2, light)
    g(1, 3, 14, 12, body)
    g(1, 3, 14, 3, light)
    g(2, 13, 13, 13, shade)
    # label: red stripe, a "handwritten" line and a dark window around the reels
    g(2, 4, 13, 11, label)
    g(2, 4, 13, 4, stripe)
    g(3, 5, 10, 5, ink)
    g(4, 7, 11, 10, window)
    g(5, 8, 6, 9, reel)
    g(9, 8, 10, 9, reel)
    # bottom guide (trapezoid) with its two holes
    g(4, 12, 11, 12, shade)
    g(5, 12, 5, 12, window)
    g(10, 12, 10, 12, window)

    if k >= 2:  # finer detail when there is room
        for cx in (5, 9):            # round the reels and open their hubs
            x0, y0, w = cx * k, 8 * k, 2 * k
            for dx, dy in ((0, 0), (w - 1, 0), (0, w - 1), (w - 1, w - 1)):
                dot(x0 + dx, y0 + dy, window)
            for dx, dy in ((1, 1), (2, 1), (1, 2), (2, 2)):
                dot(x0 + dx, y0 + dy, (70, 80, 100))
        for x in range(4 * k + 1, 12 * k - 1):  # tape running across the window
            dot(x, 10 * k + 1, (96, 70, 62))
        for x in range(3 * k, 8 * k):  # a second, shorter label line
            dot(x, 6 * k, ink)
        for x in (2 * k, 14 * k - 1):  # screws
            dot(x, 12 * k, shade)
            dot(x, 12 * k + 1, (60, 82, 140))
    return img


COVER_STYLES = {
    "equalizer": cover_equalizer,
    "note": cover_note,
    "cassette": cover_cassette,
    "vinyl": lambda n: placeholder_cover(),
}


# ──────────────────────────────────────────────────────────────────────────────
# Artist photos (Deezer's public search, cached on disk)
# ──────────────────────────────────────────────────────────────────────────────
ARTIST_CACHE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "groovetty" / "artists"
UNKNOWN_ARTISTS = {"", "unknown", "unknown artist", "various artists", "various", "va", "artist"}


def _norm_name(name: str) -> str:
    import unicodedata
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    text = "".join(ch for ch in text if ch.isalnum() or ch == " ").strip()
    if text.startswith("the "):
        text = text[4:]
    return text.replace(" ", "")


def _artist_candidates(artist: str) -> list[str]:
    """The full name first, then the main artist of "A feat. B", "A & B", "A, B"…"""
    import re
    names = [artist.strip()]
    main = re.split(r"\s+(?:feat\.?|ft\.?|featuring|with|x|vs\.?)\s+|\s*[,;/&+]\s*", artist,
                    maxsplit=1, flags=re.IGNORECASE)[0].strip()
    if main and main not in names:
        names.append(main)
    return names


def artist_photo(artist: str, timeout: float = 6) -> Image.Image | None:
    """Photo of the artist from Deezer, only when the name found matches the track's artist."""
    if _norm_name(artist) in {_norm_name(a) for a in UNKNOWN_ARTISTS}:
        return None
    from urllib.parse import quote
    for name in _artist_candidates(artist):
        key = _norm_name(name)
        if not key:
            continue
        jpg, miss = ARTIST_CACHE / f"{key}.jpg", ARTIST_CACHE / f"{key}.none"
        if jpg.exists():
            try:
                return Image.open(jpg).convert("RGB")
            except Exception:
                jpg.unlink(missing_ok=True)
        if miss.exists() and time.time() - miss.stat().st_mtime < 30 * 86400:
            continue
        try:
            req = urllib.request.Request(
                f"https://api.deezer.com/search/artist?q={quote(name)}&limit=5",
                headers={"User-Agent": "Groovetty"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                results = json.load(r).get("data") or []
        except Exception:
            return None  # offline: try again next time
        match = next((a for a in results if _norm_name(a.get("name", "")) == key), None)
        url = match and (match.get("picture_xl") or match.get("picture_big"))
        # Deezer's generic silhouette has an empty image hash in its URL
        img = fetch_image(url, timeout) if url and "/artist//" not in url else None
        ARTIST_CACHE.mkdir(parents=True, exist_ok=True)
        if img is None:
            miss.touch()
            continue
        try:
            img.save(jpg, "JPEG", quality=90)
        except OSError:
            pass
        return img
    return None


def fetch_image(url: str, timeout: float = 10) -> Image.Image | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read(8 * 1024 * 1024)
        return Image.open(BytesIO(data)).convert("RGB")
    except Exception:
        return None


# ──────────────────────────────────────────────────────────────────────────────
# Online links (YouTube, Bandcamp and anything else yt-dlp supports)
# ──────────────────────────────────────────────────────────────────────────────
def is_link(text: str) -> bool:
    return text.strip().lower().startswith(("http://", "https://"))


def ytdlp_cmd() -> list[str] | None:
    local = Path(sys.executable).with_name("yt-dlp")
    if local.exists():
        return [str(local)]
    found = shutil.which("yt-dlp")
    return [found] if found else None


def ytdlp_json(url: str, flat: bool = False, limit: int = 100, timeout: float = 120) -> dict | None:
    """Runs yt-dlp -J. flat=True lists playlists/channels without opening every entry."""
    base = ytdlp_cmd()
    if not base:
        return None
    args = base + ["-J", "--no-warnings"]
    if shutil.which("node") and not shutil.which("deno"):
        args += ["--js-runtimes", "node"]
    if flat:
        args += ["--flat-playlist", "--playlist-end", str(limit)]
    else:
        args += ["--no-playlist", "-f", "bestaudio/best"]
    # Bandcamp needs browser impersonation; for other sites try it only as a fallback.
    attempts = ([["--impersonate", "firefox"], []] if site_of(url) == "Bandcamp"
                else [[], ["--impersonate", "firefox"]])
    for extra in attempts:
        try:
            out = subprocess.run(args + extra + [url], capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            continue
        if out.returncode == 0 and out.stdout.strip():
            try:
                return json.loads(out.stdout)
            except ValueError:
                pass
    return None


def site_of(url: str) -> str:
    from urllib.parse import urlparse
    host = (urlparse(url).hostname or "").lower()
    if host == "bandcamp.com" or host.endswith(".bandcamp.com"):
        return "Bandcamp"
    if host.endswith(("youtube.com", "youtu.be")):
        return "YouTube"
    return ""


def _source_name(info: dict, url: str) -> str:
    key = (info.get("extractor_key") or info.get("ie_key") or "").lower()
    if "bandcamp" in key:
        return "Bandcamp"
    if "youtube" in key:
        return "YouTube"
    return site_of(url) or info.get("extractor_key") or "Web"


ACODECS = {"opus": "Opus", "vorbis": "Vorbis", "mp3": "MP3", "flac": "FLAC", "aac": "AAC", "mp4a": "AAC"}


def track_from_info(e: dict, parent: dict | None = None) -> Track:
    parent = parent or {}
    page = e.get("webpage_url") or e.get("original_url") or e.get("url") or ""
    source = _source_name(e, page)
    title = e.get("track") or e.get("title") or page
    artist = (e.get("artist") or e.get("creator") or e.get("uploader") or e.get("channel")
              or parent.get("artist") or parent.get("uploader") or parent.get("channel") or "")
    album = e.get("album") or ""
    if not album and source == "Bandcamp" and parent.get("_type") == "playlist":
        album = parent.get("title") or ""
    year = str(e.get("release_year") or (e.get("upload_date") or "")[:4] or "")
    thumb = e.get("thumbnail")
    if not thumb and e.get("thumbnails"):
        thumb = (e["thumbnails"][-1] or {}).get("url")
    acodec = (e.get("acodec") or "").lower()
    codec = next((v for k, v in ACODECS.items() if acodec.startswith(k)), acodec.upper() if acodec not in ("", "none") else "Stream")
    return Track(
        path=None, title=str(title), artist=str(artist), album=str(album), year=year,
        genre=str(e.get("genre") or ""), track_no=str(e.get("track_number") or ""),
        duration=float(e.get("duration") or 0), bitrate=int((e.get("abr") or 0) * 1000),
        sample_rate=int(e.get("asr") or 0), channels=int(e.get("audio_channels") or 0),
        bits=None, codec=codec, bitrate_mode="",
        size=int(e.get("filesize") or e.get("filesize_approx") or 0),
        url=page, source=source, thumb=thumb,
    )


def _is_collection(e: dict, url: str) -> bool:
    if e.get("_type") == "playlist":
        return True
    key = (e.get("ie_key") or "").lower()
    return ("bandcamp" in url and "/album/" in url) or "album" in key or "playlist" in key or "tab" in key


def resolve_link(url: str, on_batch, limit: int = 100) -> int:
    """Turns a link (track, album, playlist or channel) into Tracks, sent in batches."""
    info = ytdlp_json(url, flat=True, limit=limit)
    if not info:
        raise RuntimeError("yt-dlp could not open this link")
    count = 0

    def emit(batch: list[Track]) -> None:
        nonlocal count
        if batch:
            on_batch(batch)
            count += len(batch)

    def walk(node: dict, parent: dict | None, depth: int) -> None:
        if node.get("_type") != "playlist":
            emit([track_from_info(node, parent)])
            return
        batch: list[Track] = []
        for e in node.get("entries") or []:
            if count + len(batch) >= limit:
                break
            if not e:
                continue
            u = e.get("url") or e.get("webpage_url") or ""
            if depth < 2 and _is_collection(e, u):
                emit(batch)
                batch = []
                sub = ytdlp_json(u, flat=True, limit=limit - count)
                if sub:
                    walk(sub, node, depth + 1)
                continue
            if not e.get("title"):  # e.g. Bandcamp lists: open the entry for its details
                full = ytdlp_json(u)
                if not full:
                    continue
                emit(batch)
                emit([track_from_info(full, node)])
                batch = []
                continue
            batch.append(track_from_info(e, node))
            if len(batch) >= 20:
                emit(batch)
                batch = []
        emit(batch)

    walk(info, None, 0)
    return count


def image_to_text(img: Image.Image, cols: int, rows: int) -> Text:
    """Converts an image to true-color ▀ blocks (2 pixels per cell)."""
    w, h = img.size
    s = min(w, h)
    img = img.crop(((w - s) // 2, (h - s) // 2, (w - s) // 2 + s, (h - s) // 2 + s))
    if img.size != (cols, rows * 2):
        img = img.resize((cols, rows * 2), Image.LANCZOS)
    px = img.load()
    text = Text()
    for y in range(0, rows * 2, 2):
        for x in range(cols):
            t = px[x, y]
            b = px[x, y + 1]
            text.append("▀", style=f"#{t[0]:02x}{t[1]:02x}{t[2]:02x} on #{b[0]:02x}{b[1]:02x}{b[2]:02x}")
        if y < rows * 2 - 2:
            text.append("\n")
    return text


QUADRANTS = {1: "▘", 2: "▝", 4: "▖", 8: "▗", 3: "▀", 5: "▌", 6: "▞", 15: "█"}
_QUAD_BITS = np.array([1, 2, 4, 8])


def photo_to_text(img: Image.Image, cols: int, rows: int) -> Text:
    """Draws a photo with quadrant blocks (2×2 sub-pixels per cell, the best two colors each).

    This doubles the horizontal detail of plain ▀ half blocks. The photo also gets a light
    boost in color, contrast and sharpness so faces and shapes survive the tiny size.
    """
    w, h = img.size
    s = min(w, h)
    img = img.crop(((w - s) // 2, (h - s) // 2, (w - s) // 2 + s, (h - s) // 2 + s))
    img = ImageEnhance.Contrast(ImageEnhance.Color(img).enhance(1.12)).enhance(1.06)
    img = img.resize((cols * 2, rows * 2), Image.LANCZOS)
    img = img.filter(ImageFilter.UnsharpMask(radius=0.8, percent=70, threshold=2))
    a = (np.asarray(img, dtype=np.float32)
         .reshape(rows, 2, cols, 2, 3).transpose(0, 2, 1, 3, 4).reshape(rows, cols, 4, 3))
    # every way to split the 4 sub-pixels in two groups, plus "one flat color"
    masks = [15, 1, 2, 4, 8, 3, 5, 6]
    errs, fgs, bgs = [], [], []
    for m in masks:
        sel = (_QUAD_BITS & m) > 0
        fg = a[:, :, sel].mean(axis=2)
        err = ((a[:, :, sel] - fg[:, :, None]) ** 2).sum(axis=(2, 3))
        if sel.all():
            bg = fg
        else:
            bg = a[:, :, ~sel].mean(axis=2)
            err = err + ((a[:, :, ~sel] - bg[:, :, None]) ** 2).sum(axis=(2, 3))
        errs.append(err)
        fgs.append(fg)
        bgs.append(bg)
    best = np.argmin(np.stack(errs), axis=0)
    fgs, bgs = np.stack(fgs).astype(int), np.stack(bgs).astype(int)
    text = Text()
    for r in range(rows):
        for c in range(cols):
            k = best[r, c]
            f, b = fgs[k, r, c], bgs[k, r, c]
            text.append(QUADRANTS[masks[k]],
                        style=f"#{f[0]:02x}{f[1]:02x}{f[2]:02x} on #{b[0]:02x}{b[1]:02x}{b[2]:02x}")
        if r < rows - 1:
            text.append("\n")
    return text


def decode_pcm(src: Path | str, duration: float,
               headers: dict | None = None) -> tuple[np.ndarray, int] | None:
    """Decodes the audio (a file or a stream URL) to mono PCM for the spectrum analyzer."""
    if not shutil.which("ffmpeg"):
        return None
    sr = 22050 if duration < 20 * 60 else 11025
    cmd = ["ffmpeg", "-v", "quiet", "-nostdin"]
    if headers:
        ua = headers.get("User-Agent")
        if ua:
            cmd += ["-user_agent", ua]
        rest = "".join(f"{k}: {v}\r\n" for k, v in headers.items() if k.lower() != "user-agent")
        if rest:
            cmd += ["-headers", rest]
    cmd += ["-i", str(src), "-vn", "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=120 if isinstance(src, Path) else 600)
    except (OSError, subprocess.SubprocessError):
        return None
    if not out.stdout:
        return None
    return np.frombuffer(out.stdout, dtype=np.int16), sr


# ──────────────────────────────────────────────────────────────────────────────
# Widgets
# ──────────────────────────────────────────────────────────────────────────────
class TopBar(Static):
    def on_mount(self) -> None:
        self.info = ""
        self.set_interval(1, self.refresh)

    def render(self) -> Text:
        left = Text()
        left.append(" ◆ ", style=f"bold {ACCENT2}")
        left.append(APP_NAME, style=f"bold {TEXT}")
        left.append(f"  v{VERSION}", style=MUTED)
        right = Text()
        right.append(self.info, style=MUTED)
        right.append("   ")
        right.append(datetime.now().strftime("%H:%M"), style=f"bold {ACCENT}")
        right.append(" ")
        pad = max(1, self.size.width - left.cell_len - right.cell_len)
        return left + Text(" " * pad) + right


# Set by main() when the terminal can show real images (Kitty graphics protocol or Sixel).
GRAPHICS_WIDGET = None


def detect_graphics(force: bool = False):
    """Returns textual-image's widget class when the terminal shows real pixels, else None.

    It has to query the terminal before Textual starts. Only terminals known for it
    (Kitty, WezTerm, foot, Konsole) are asked, unless forced, so other terminals start fast.
    """
    term = os.environ.get("TERM", "")
    known = (os.environ.get("KITTY_WINDOW_ID") or term == "xterm-kitty" or term == "foot"
             or os.environ.get("TERM_PROGRAM") == "WezTerm" or os.environ.get("KONSOLE_VERSION"))
    if not (known or force) or not sys.stdout.isatty():
        return None
    try:
        from textual_image.renderable import Image as best
        from textual_image.renderable.sixel import Image as sixel
        from textual_image.renderable.tgp import Image as tgp
        from textual_image.widget import Image as widget
    except Exception:
        return None
    return widget if best in (tgp, sixel) else None


class Cover(Widget):
    DEFAULT_CSS = """
    Cover > #cover-blocks { width: 100%; height: 100%; }
    Cover > #cover-photo { width: 100%; height: 100%; display: none; }
    """

    def __init__(self, cols: int = 32, rows: int = 16, **kw):
        super().__init__(**kw)
        self.COLS, self.ROWS = cols, rows

    def compose(self) -> ComposeResult:
        yield Static(id="cover-blocks")
        if GRAPHICS_WIDGET is not None:
            yield GRAPHICS_WIDGET(id="cover-photo")

    def on_mount(self) -> None:
        self.show_placeholder()

    def _show(self, photo: bool) -> None:
        if GRAPHICS_WIDGET is not None:
            self.query_one("#cover-photo").display = photo
        self.query_one("#cover-blocks", Static).display = not photo

    def show_placeholder(self) -> None:
        style = getattr(self.app, "cover_style", "equalizer")
        art = COVER_STYLES.get(style, cover_equalizer)(self.COLS)
        self.query_one("#cover-blocks", Static).update(image_to_text(art, self.COLS, self.ROWS))
        self._show(False)  # pixel art: exact half blocks

    def show_image(self, img: Image.Image) -> None:
        if GRAPHICS_WIDGET is not None:  # the real photo, at the terminal's full resolution
            w, h = img.size
            s = min(w, h)
            square = img.crop(((w - s) // 2, (h - s) // 2, (w - s) // 2 + s, (h - s) // 2 + s))
            self.query_one("#cover-photo").image = square.resize((min(s, 600),) * 2, Image.LANCZOS)
            self._show(True)
        else:  # photos and covers drawn with quadrant blocks
            self.query_one("#cover-blocks", Static).update(photo_to_text(img, self.COLS, self.ROWS))
            self._show(False)


class TrackInfo(Static):
    def __init__(self, compact: bool = False, **kw):
        super().__init__(**kw)
        self.compact = compact

    def show(self, t: Track | None, live: dict) -> None:
        if t is None:
            msg = Text()
            if self.compact:
                msg.append("\nNothing playing\n\n", style=f"bold {TEXT}")
                msg.append("Loading tracks…", style=MUTED)
                self.update(msg)
                return
            msg.append("\nNothing playing\n\n", style=f"bold {TEXT}")
            msg.append("Select a track with ", style=MUTED)
            msg.append("Enter", style=f"bold {ACCENT}")
            msg.append(" or press ", style=MUTED)
            msg.append("Space", style=f"bold {ACCENT}")
            msg.append(".", style=MUTED)
            self.update(msg)
            return

        from rich.console import Group

        def line(text: str, style: str) -> Text:  # one line, cut with … when too long
            return Text(text, style=style, no_wrap=True, overflow="ellipsis")

        album = line(t.album or "Unknown album", f"italic {MUTED}")
        if t.year:
            album.append(f"  ·  {t.year}", style=MUTED)
        head = Group(line(t.title, f"bold {TEXT}"),
                     line(t.artist or "Unknown artist", ACCENT2),
                     album, Text(""))

        grid = Table.grid(padding=(0, 2))
        grid.add_column(style=MUTED, no_wrap=True, min_width=8)
        grid.add_column(style=TEXT, overflow="ellipsis", no_wrap=True)

        sr = live.get("samplerate") or t.sample_rate
        ch = live.get("channels") or t.channels
        ch_txt = {1: "Mono", 2: "Stereo"}.get(ch, f"{ch} channels" if ch else "—")
        quality = [f"{sr / 1000:g} kHz" if sr else "—"]
        if t.bits:
            quality.append(f"{t.bits}-bit")
        quality.append(ch_txt)

        br = t.bitrate // 1000 if t.bitrate else 0
        fmt = Text(t.codec, style=f"bold {WARM}")
        if br:
            fmt.append(f"  {br} kbps", style=TEXT)
        if t.bitrate_mode:
            fmt.append(f" {t.bitrate_mode}", style=MUTED)
        lbr = live.get("bitrate")
        if lbr and not self.compact:
            fmt.append(f"  (current {int(lbr) // 1000} kbps)", style=MUTED)

        if self.compact:
            grid.add_row("Format", fmt)
            grid.add_row("Audio", "  ·  ".join(quality))
            if t.url:
                grid.add_row("Source", Text(t.source, style=f"bold {CYAN}"))
            else:
                grid.add_row("Genre", t.genre or "—")
            from rich.console import Group
            self.update(Group(head, grid))
            return

        grid.add_row("Genre", t.genre or "—")
        grid.add_row("Track", t.track_no or "—")
        grid.add_row("Duration", fmt_time(t.duration or live.get("duration")))
        grid.add_row("Format", fmt)
        grid.add_row("Audio", "  ·  ".join(quality))
        if t.url:
            grid.add_row("Source", Text(t.source, style=f"bold {CYAN}"))
            grid.add_row("Link", Text(t.url.split("://", 1)[-1], style=MUTED))
        else:
            grid.add_row("Size", fmt_size(t.size))
            try:
                shown = "~/" + str(t.path.relative_to(Path.home()))
            except ValueError:
                shown = str(t.path)
            grid.add_row("File", Text(shown, style=MUTED))

        from rich.console import Group
        self.update(Group(head, grid))


class Spectrum(Widget):
    CHARS = " ▁▂▃▄▅▆▇█"
    N = 2048

    def __init__(self, bar_w: int = 2, **kw):
        super().__init__(**kw)
        self.bar_w = bar_w
        self.samples: np.ndarray | None = None
        self.sr = 22050
        self.levels = np.zeros(0)
        self.peaks = np.zeros(0)
        self.ref_db = 60.0
        self.window = np.hanning(self.N).astype(np.float32)

    def on_mount(self) -> None:
        self.set_interval(1 / 30, self.tick)

    def set_audio(self, data: tuple[np.ndarray, int] | None) -> None:
        if data is None:
            self.samples = None
        else:
            self.samples, self.sr = data

    def tick(self) -> None:
        app: Groovetty = self.app  # type: ignore[assignment]
        nb = max(4, (self.size.width + 1) // (self.bar_w + 1))
        if len(self.levels) != nb:
            self.levels = np.zeros(nb)
            self.peaks = np.zeros(nb)
        target = np.zeros(nb)
        if self.samples is not None and app.is_playing():
            i = int(app.current_position() * self.sr)
            seg = self.samples[max(0, i - self.N // 2): i + self.N // 2]
            if len(seg) == self.N:
                mag = np.abs(np.fft.rfft(seg.astype(np.float32) * self.window))
                freqs = np.fft.rfftfreq(self.N, 1 / self.sr)
                edges = np.geomspace(40, min(16000, self.sr / 2), nb + 1)
                idx = np.searchsorted(freqs, edges)
                vals = np.empty(nb)
                for k in range(nb):
                    a, b = idx[k], max(idx[k + 1], idx[k] + 1)
                    vals[k] = mag[a:b].max() if a < len(mag) else 0
                db = 20 * np.log10(vals + 1e-6)
                # slight treble boost for visual balance
                db += np.linspace(0, 9, nb)
                self.ref_db = max(self.ref_db - 0.05, float(db.max()))
                target = np.clip((db - (self.ref_db - 48)) / 48, 0, 1)
        rising = target > self.levels
        self.levels = np.where(rising, self.levels * 0.35 + target * 0.65,
                               np.maximum(self.levels - 0.045, 0))
        self.peaks = np.where(self.levels > self.peaks, self.levels, np.maximum(self.peaks - 0.012, 0))
        self.refresh()

    def render(self) -> Text:
        h = max(1, self.size.height)
        w = self.size.width
        nb = len(self.levels)
        used = nb * (self.bar_w + 1) - 1
        left_pad = max(0, (w - used) // 2)
        text = Text()
        for r in range(h):
            fr = h - 1 - r  # row counted from the bottom
            color = lerp_color(SPECTRUM_STOPS, fr / max(1, h - 1))
            text.append(" " * left_pad)
            for k in range(nb):
                fill = self.levels[k] * h
                v = min(max(fill - fr, 0), 1)
                ch = self.CHARS[int(round(v * 8))]
                peak_row = int(self.peaks[k] * h - 0.001)
                if ch == " " and peak_row == fr and self.peaks[k] > 0.02:
                    text.append("▁" * self.bar_w, style=f"{MUTED}")
                else:
                    text.append(ch * self.bar_w, style=color)
                if k < nb - 1:
                    text.append(" ")
            if r < h - 1:
                text.append("\n")
        return text


class Transport(Widget):
    """Bottom bar: state, progress (click to seek), volume and modes."""

    def __init__(self, compact: bool = False, **kw):
        super().__init__(**kw)
        self.compact = compact

    def _progress(self, bar_w: int, frac: float, has_track: bool) -> Text:
        knob = int(frac * (bar_w - 1))
        line = Text()
        for x in range(bar_w):
            if x < knob:
                line.append("━", style=lerp_color(SPECTRUM_STOPS[:3], x / max(1, bar_w)))
            elif x == knob and has_track:
                line.append("●", style=f"bold {TEXT}")
            else:
                line.append("─", style=BORDER)
        return line

    def _render_compact(self) -> Text:
        app: Groovetty = self.app  # type: ignore[assignment]
        w = self.size.width
        t = app.current_track()
        pos = app.current_position()
        dur = app.duration or (t.duration if t else 0)

        left = Text()
        if t is not None and app.loading:
            left.append(" … ", style=f"bold {BG} on {CYAN}")
        elif t is None:
            left.append(" ■ ", style=f"bold {BG} on {MUTED}")
        elif app.paused:
            left.append(" ❚❚ ", style=f"bold {BG} on {WARM}")
        else:
            left.append(" ▶ ", style=f"bold {BG} on {GREEN}")
        left.append(f"  {fmt_time(pos if t else None)}  ", style=TEXT)

        right = Text()
        right.append(f"  {fmt_time(dur if t else None)}   ", style=MUTED)
        right.append("⇄", style=f"bold {CYAN}" if app.shuffle else MUTED)
        right.append("  ")
        rep_txt = {"off": ("↻ ", MUTED), "all": ("↻ ", f"bold {CYAN}"), "one": ("↻¹", f"bold {CYAN}")}
        right.append(rep_txt[app.repeat][0], style=rep_txt[app.repeat][1])
        right.append("   VOL ", style=MUTED)
        vol = int(app.volume)
        filled = round(min(vol, 100) / 100 * 10)
        right.append("▮" * filled, style=MUTED if app.muted else ACCENT)
        right.append("▮" * (10 - filled), style=BORDER)
        right.append(" MUTE" if app.muted else f" {vol:>3}%", style=MUTED if app.muted else TEXT)

        bar_w = max(5, w - left.cell_len - right.cell_len)
        self.bar_x0, self.bar_w = left.cell_len, bar_w
        frac = min(max(pos / dur, 0), 1) if (t and dur) else 0
        return left + self._progress(bar_w, frac, t is not None) + right

    def on_mount(self) -> None:
        self.bar_x0 = 0
        self.bar_w = 1
        self.set_interval(0.2, self.refresh)

    def render(self) -> Text:
        if self.compact:
            return self._render_compact()
        app: Groovetty = self.app  # type: ignore[assignment]
        w = self.size.width
        t = app.current_track()
        pos = app.current_position()
        dur = app.duration or (t.duration if t else 0)

        # Line 1
        l1 = Text()
        if t is not None and app.loading:
            l1.append(" … LOADING ", style=f"bold {BG} on {CYAN}")
        elif t is None:
            l1.append(" ■ STOPPED ", style=f"bold {BG} on {MUTED}")
        elif app.paused:
            l1.append(" ❚❚ PAUSED ", style=f"bold {BG} on {WARM}")
        else:
            l1.append(" ▶ PLAYING ", style=f"bold {BG} on {GREEN}")
        if t:
            l1.append("  ")
            l1.append(t.title, style=f"bold {TEXT}")
            if t.artist:
                l1.append("  —  ", style=MUTED)
                l1.append(t.artist, style=ACCENT2)

        r1 = Text()
        r1.append("⇄ Shuffle", style=f"bold {CYAN}" if app.shuffle else MUTED)
        r1.append("   ")
        rep = {"off": ("↻ Repeat", MUTED), "all": ("↻ Repeat all", f"bold {CYAN}"),
               "one": ("↻ Repeat one", f"bold {CYAN}")}[app.repeat]
        r1.append(rep[0], style=rep[1])
        r1.append("   ")
        vol = int(app.volume)
        icon = "🔇" if app.muted else ("🔈" if vol < 35 else "🔉" if vol < 70 else "🔊")
        r1.append(icon + " ")
        blocks = 10
        filled = round(min(vol, 100) / 100 * blocks)
        vcol = MUTED if app.muted else ACCENT
        r1.append("▮" * filled, style=vcol)
        r1.append("▯" * (blocks - filled), style=BORDER)
        r1.append(f" {vol:>3}% ", style=TEXT if not app.muted else MUTED)

        max_l1 = max(0, w - r1.cell_len - 1)
        l1.truncate(max_l1, overflow="ellipsis")
        line1 = l1 + Text(" " * max(1, w - l1.cell_len - r1.cell_len)) + r1

        # Line 2: progress bar
        cur = fmt_time(pos if t else None)
        tot = fmt_time(dur if t else None)
        left = f" {cur}  "
        right = f"  {tot} "
        bar_w = max(5, w - len(left) - len(right))
        self.bar_x0, self.bar_w = len(left), bar_w
        frac = min(max(pos / dur, 0), 1) if (t and dur) else 0
        knob = int(frac * (bar_w - 1))
        line2 = Text(left, style=TEXT)
        for x in range(bar_w):
            if x < knob:
                line2.append("━", style=lerp_color(SPECTRUM_STOPS[:3], x / max(1, bar_w)))
            elif x == knob and t:
                line2.append("●", style=f"bold {TEXT}")
            else:
                line2.append("─", style=BORDER)
        line2.append(right, style=MUTED)
        return line1 + Text("\n\n") + line2

    def on_click(self, event) -> None:
        app: Groovetty = self.app  # type: ignore[assignment]
        on_bar = event.y == 0 if self.compact else event.y >= 1
        if on_bar and app.current_track() and app.duration:
            frac = (event.x - self.bar_x0) / max(1, self.bar_w)
            if 0 <= frac <= 1:
                app.mpv.command("seek", frac * 100, "absolute-percent")


class ConfirmDialog(ModalScreen):
    """A yes/no question. Cancel has the focus, so Enter never clears by accident."""

    DEFAULT_CSS = f"""
    ConfirmDialog {{ align: center middle; background: {BG} 60%; }}
    #confirm {{
        width: 56; height: auto; padding: 1 2;
        border: round {WARM}; background: {PANEL};
    }}
    #confirm-title {{ color: {TEXT}; text-style: bold; }}
    #confirm-text {{ color: {MUTED}; margin: 1 0; }}
    #confirm-buttons {{ height: 1; align-horizontal: right; }}
    #confirm-buttons Button {{
        height: 1; min-width: 10; border: none; margin: 0 0 0 2; padding: 0 2;
        background: #1d2433; color: {TEXT};
    }}
    #confirm-buttons Button:focus {{ text-style: bold reverse; }}
    #confirm-buttons #yes {{ background: {RED}; color: {BG}; text-style: bold; }}
    """

    BINDINGS = [Binding("escape", "no", "Cancel", show=False),
                Binding("n", "no", "No", show=False), Binding("y", "yes", "Yes", show=False)]

    def __init__(self, title: str, text: str, yes: str = "Yes"):
        super().__init__()
        self._title, self._text, self._yes = title, text, yes

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm"):
            yield Static(self._title, id="confirm-title")
            yield Static(self._text, id="confirm-text")
            with Horizontal(id="confirm-buttons"):
                yield Button("Cancel", id="no")
                yield Button(self._yes, id="yes")

    def on_mount(self) -> None:
        self.query_one("#no", Button).focus()

    @on(Button.Pressed, "#yes")
    def action_yes(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#no")
    def action_no(self) -> None:
        self.dismiss(False)


def read_clipboard() -> str:
    """Text from the desktop clipboard, through whichever tool is installed."""
    for cmd in (["wl-paste", "--no-newline"], ["xclip", "-o", "-selection", "clipboard"],
                ["xsel", "--clipboard", "--output"]):
        if shutil.which(cmd[0]):
            try:
                out = subprocess.run(cmd, capture_output=True, text=True, timeout=2)
            except (OSError, subprocess.SubprocessError):
                continue
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
    return ""


class AddDialog(ModalScreen):
    """Asks for a file, a folder or a link (YouTube, Bandcamp…)."""

    DEFAULT_CSS = f"""
    AddDialog {{ align: center middle; background: {BG} 60%; }}
    #dialog {{
        width: 76; max-width: 95%; height: auto; padding: 1 2;
        border: round {ACCENT}; background: {PANEL};
    }}
    #dialog-title {{ color: {TEXT}; text-style: bold; }}
    #dialog-hint {{ color: {MUTED}; margin: 0 0 1 0; }}
    #add-input {{ border: tall {BORDER}; background: #151b26; }}
    #add-input:focus {{ border: tall {ACCENT}; }}
    #dialog-buttons {{ height: 1; margin: 1 0 0 0; align-horizontal: right; }}
    #dialog-buttons Button {{
        height: 1; min-width: 10; border: none; margin: 0 0 0 2; padding: 0 2;
        background: #1d2433; color: {TEXT};
    }}
    #dialog-buttons Button:focus {{ text-style: bold; background: #283457; }}
    #dialog-buttons #ok {{ background: {ACCENT}; color: {BG}; text-style: bold; }}
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("ctrl+v", "paste_clipboard", "Paste", show=False, priority=True),
    ]

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static("＋ Add music", id="dialog-title")
            yield Static("A file or folder, or a YouTube / Bandcamp link "
                         "(track, album, playlist or channel).\n"
                         f"[{ACCENT}]Ctrl+Shift+V[/] pastes a link.", id="dialog-hint")
            yield Input(placeholder="~/Music/song.mp3   or   https://…", id="add-input")
            with Horizontal(id="dialog-buttons"):
                if shutil.which("zenity"):
                    yield Button("Browse…", id="browse")
                yield Button("Cancel", id="cancel")
                yield Button("Add", id="ok")

    def on_mount(self) -> None:
        self.query_one("#add-input", Input).focus()

    def action_paste_clipboard(self) -> None:
        text = read_clipboard()
        if text:
            box = self.query_one("#add-input", Input)
            box.insert_text_at_cursor(text.splitlines()[0])
            box.focus()
        else:
            self.notify("Paste with Ctrl+Shift+V (the terminal's paste).", timeout=3)

    @on(Input.Submitted, "#add-input")
    def _submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip() or None)

    @on(Button.Pressed, "#ok")
    def _ok(self) -> None:
        self.dismiss(self.query_one("#add-input", Input).value.strip() or None)

    @on(Button.Pressed, "#cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#browse")
    def _browse(self) -> None:
        self._pick_files()

    @work(thread=True, exclusive=True)
    def _pick_files(self) -> None:
        try:
            out = subprocess.run(
                ["zenity", "--file-selection", "--multiple", "--separator=\n",
                 "--title=Add music to Groovetty"],
                capture_output=True, text=True, timeout=600,
            )
        except (OSError, subprocess.SubprocessError):
            return
        picked = out.stdout.strip()
        if out.returncode == 0 and picked:
            self.app.call_from_thread(self.dismiss, picked)


# ──────────────────────────────────────────────────────────────────────────────
# Application
# ──────────────────────────────────────────────────────────────────────────────
PLAYBACK_ACTIONS = {
    "toggle_pause", "next", "prev", "seek", "volume", "mute", "shuffle", "repeat", "add",
}


class Groovetty(App):
    TITLE = "Groovetty"
    CSS = f"""
    Screen {{ background: {BG}; color: {TEXT}; }}
    TopBar {{ height: 1; background: #11151d; }}
    #main {{ height: 1fr; padding: 0 1; }}
    #left {{ width: 46%; min-width: 44; }}
    #right {{ width: 1fr; }}
    .panel {{
        border: round {BORDER};
        border-title-color: {ACCENT};
        border-title-style: bold;
        border-subtitle-color: {MUTED};
        background: {PANEL};
    }}
    .panel:focus-within {{ border: round {ACCENT}; }}
    #library {{ height: 1fr; }}
    #library-bar {{ height: 1; margin: 0 0 1 0; }}
    #filter {{
        width: 1fr; height: 1; border: none; padding: 0 1;
        background: #151b26; color: {TEXT};
    }}
    #clear-btn {{
        height: 1; min-width: 9; border: none; padding: 0 1; margin: 0 0 0 1;
        background: #1d2433; color: {WARM}; text-style: bold;
    }}
    #clear-btn:hover, #clear-btn:focus {{ background: #33283a; }}
    #filter:focus {{ background: #1a2231; }}
    #playlist {{ height: 1fr; background: {PANEL}; scrollbar-size-vertical: 1; }}
    #playlist > .datatable--header {{ background: {PANEL}; color: {MUTED}; text-style: bold; }}
    #playlist > .datatable--cursor {{ background: #283457; color: {TEXT}; text-style: bold; }}
    #playlist > .datatable--hover {{ background: #1a2131; }}
    #playlist > .datatable--even-row {{ background: #11161f; }}
    #playlist > .datatable--odd-row {{ background: {PANEL}; }}
    #nowplaying {{ height: 20; padding: 1 2 0 2; }}
    #cover {{ width: 32; height: 16; }}
    #info {{ width: 1fr; padding: 0 0 0 3; }}
    #spectrum-panel {{ height: 1fr; min-height: 5; padding: 1 1 0 1; }}
    #spectrum {{ height: 1fr; }}
    #transport {{ height: 5; padding: 0 1; }}
    Transport {{ height: 3; }}
    Footer {{ background: #11151d; }}
    Footer FooterKey .footer-key--key {{ background: #1d2433; color: {ACCENT}; }}
    Footer FooterKey .footer-key--description {{ color: {MUTED}; }}
    """

    ENABLE_COMMAND_PALETTE = False

    BINDINGS = [
        Binding("space", "toggle_pause", "Play/Pause", priority=True),
        Binding("n", "next", "Next", priority=True),
        Binding("p", "prev", "Previous", priority=True),
        Binding("right", "seek(5)", "+5s", show=False, priority=True),
        Binding("left", "seek(-5)", "-5s", show=False, priority=True),
        Binding("shift+right", "seek(30)", "+30s", show=False, priority=True),
        Binding("shift+left", "seek(-30)", "-30s", show=False, priority=True),
        Binding("plus,equals_sign", "volume(5)", "Vol+", key_display="+", priority=True),
        Binding("minus", "volume(-5)", "Vol-", key_display="-", priority=True),
        Binding("m", "mute", "Mute", priority=True),
        Binding("s", "shuffle", "Shuffle", priority=True),
        Binding("r", "repeat", "Repeat", priority=True),
        Binding("slash", "focus_filter", "Search", key_display="/"),
        Binding("x", "mark", "Mark"),
        Binding("delete", "remove", "Remove", key_display="Del"),
        Binding("c", "clear", "Clear"),
        Binding("escape", "clear_filter", "Clear", show=False),
        Binding("a", "add", "Add", priority=True),
        Binding("q", "quit", "Quit", priority=True),
    ]

    def __init__(self, sources: list[Path], links: list[str] | None = None,
                 cover_style: str = "equalizer", online_covers: bool = True,
                 saved: dict | None = None):
        super().__init__()
        self.sources = sources
        self.saved = saved          # the list from the last session, used instead of a scan
        self.scanning = False       # nothing is saved while the first scan is half done
        self._save_timer = None
        self._resume: int | None = None
        self._last_played: Track | None = None   # remembered even after stop or restore
        self.links = list(links or [])
        self.cover_style = cover_style
        self.online_covers = online_covers
        self.loading = False
        self.marked: set[int] = set()
        self.tracks: list[Track] = []
        self.shown: list[int] = []
        self.order: list[int] = []
        self.current: int | None = None
        self.paused = False
        self.pos = 0.0
        self.pos_stamp = time.monotonic()
        self.duration = 0.0
        self.volume = 70.0
        self.muted = False
        self.shuffle = False
        self.repeat = "off"
        self.live: dict = {}
        self.mpv: MPV | None = None
        self._play_token = 0

    # ── layout ───────────────────────────────────────────────────────────────
    def compose(self) -> ComposeResult:
        yield TopBar(id="topbar")
        with Horizontal(id="main"):
            with Vertical(id="left"):
                with Vertical(id="library", classes="panel"):
                    with Horizontal(id="library-bar"):
                        yield Input(placeholder="🔍  Search title, artist or album…  ( / )", id="filter")
                        yield Button("Clear", id="clear-btn")
                    yield DataTable(id="playlist", cursor_type="row", zebra_stripes=True)
            with Vertical(id="right"):
                with Horizontal(id="nowplaying", classes="panel"):
                    yield Cover(id="cover")
                    yield TrackInfo(id="info")
                with Vertical(id="spectrum-panel", classes="panel"):
                    yield Spectrum(id="spectrum")
        with Vertical(id="transport", classes="panel"):
            yield Transport()
        yield Footer()

    def on_mount(self) -> None:
        self._setup_ui()
        try:
            self.mpv = MPV(on_event=self._mpv_event_from_thread)
        except Exception as exc:
            self.exit(message=f"Could not start mpv: {exc}")
            return
        self.mpv.observe("time-pos", "pause", "volume", "mute", "duration",
                         "audio-params", "audio-bitrate")
        if self.saved is not None:
            self.call_after_refresh(self._restore_saved)
        else:
            self.scanning = True
            self.scan_library()
        for link in self.links:
            self.add_link(link)

    # ── remembering the list between sessions ────────────────────────────────
    def _restore_saved(self) -> None:
        tracks, cur = self.saved["tracks"], self.saved["current"]
        self._fit_columns()
        self._resume = cur
        if cur is not None:
            self._last_played = tracks[cur]
        if tracks:
            self._add_tracks(tracks, "")
        self._resume = None
        if cur is not None and self.current is None:
            self._show_resume(cur)
        self._library_ready()

    def _show_resume(self, i: int) -> None:
        """Full player: put the cursor on the track that was playing last time."""
        if i in self.shown:
            self.query_one(DataTable).move_cursor(row=self.shown.index(i))

    def _schedule_save(self) -> None:
        if self._save_timer is not None:
            self._save_timer.stop()
        self._save_timer = self.set_timer(1.0, self.save_now)

    def save_now(self) -> None:
        if self.scanning:
            return
        if self.current is not None:
            self._last_played = self.tracks[self.current]
        cur = next((k for k, t in enumerate(self.tracks) if t is self._last_played), None)
        save_list(self.tracks, cur)

    def _setup_ui(self) -> None:
        self.query_one("#library").border_title = "Library"
        self.query_one("#nowplaying").border_title = "Now playing"
        self.query_one("#spectrum-panel").border_title = "Spectrum"
        self.query_one("#transport").border_title = "Control"
        table = self.query_one(DataTable)
        table.add_column("", key="state", width=2)
        table.add_column("Title", key="title", width=30)
        table.add_column("Artist", key="artist", width=20)
        table.add_column("Duration", key="dur", width=8)
        self.query_one(TrackInfo).show(None, {})
        table.focus()

    def on_resize(self) -> None:
        self._fit_columns()

    def _fit_columns(self) -> None:
        table = self.query_one(DataTable)
        avail = max(30, table.size.width - 2 - 8 - 8)
        cols = table.columns
        try:
            cols[next(k for k in cols if k.value == "title")].width = int(avail * 0.6)
            cols[next(k for k in cols if k.value == "artist")].width = avail - int(avail * 0.6)
            table.refresh()
        except StopIteration:
            pass

    # ── library ──────────────────────────────────────────────────────────────
    @work(thread=True, exclusive=True, group="scan")
    def scan_library(self) -> None:
        files: list[Path] = []
        for src in self.sources:
            if src.is_file() and src.suffix.lower() in AUDIO_EXT:
                files.append(src)
            elif src.is_dir():
                for root, dirs, names in os.walk(src):
                    dirs[:] = sorted(d for d in dirs if not d.startswith("."))
                    for n in sorted(names):
                        if Path(n).suffix.lower() in AUDIO_EXT:
                            files.append(Path(root) / n)
        self.call_from_thread(self._fit_columns)
        batch: list[Track] = []
        from textual.worker import get_current_worker
        worker = get_current_worker()
        for i, f in enumerate(files, 1):
            if worker.is_cancelled:
                return
            t = read_track(f)
            if t:
                batch.append(t)
            if len(batch) >= 20 or i == len(files):
                self.call_from_thread(self._add_tracks, batch, f"Scanning… {i}/{len(files)}")
                batch = []
        self.call_from_thread(self._scan_done)

    def _scan_done(self) -> None:
        self.scanning = False
        self._schedule_save()
        self._library_ready()

    def _set_info(self, info: str) -> None:
        bar = self.query_one(TopBar)
        bar.info = info
        bar.refresh()

    def _add_tracks(self, batch: list[Track], info: str) -> None:
        table = self.query_one(DataTable)
        q = self.query_one("#filter", Input).value.lower().strip()
        start = len(self.tracks)
        self.tracks.extend(batch)
        new = list(range(start, len(self.tracks)))
        if self.shuffle:
            for i in new:
                self.order.insert(random.randint(0, len(self.order)), i)
        else:
            self.order.extend(new)
        for i in new:
            if not q or q in self.tracks[i].search_blob:
                self.shown.append(i)
                table.add_row(*self._row_cells(i), key=str(i))
        self._update_library_title()
        self._set_info(info)
        self._schedule_save()

    def _update_totals(self) -> None:
        total = sum(t.duration for t in self.tracks)
        h, m = divmod(int(total) // 60, 60)
        self._set_info(f"{len(self.tracks)} tracks  ·  {h} h {m:02d} min")

    def _library_ready(self) -> None:
        self._update_totals()
        self.query_one("#library").border_subtitle = (
            "saved list" if self.saved is not None else ", ".join(str(s) for s in self.sources)[:60])
        self._nothing_found_note()

    def _nothing_found_note(self) -> None:
        if self.tracks or self.links:
            return
        if self.saved is not None:
            self.notify("The list is empty. Press a to add music.", timeout=4)
        else:
            self.notify("No audio files found.", severity="warning")

    def _update_library_title(self) -> None:
        self.query_one("#library").border_title = (
            f"Library  [{MUTED}]{len(self.shown)}/{len(self.tracks)}[/]"
        )

    def _fill_table(self, query: str) -> None:
        table = self.query_one(DataTable)
        table.clear()
        q = query.lower().strip()
        self.shown = [i for i, t in enumerate(self.tracks) if not q or q in t.search_blob]
        for i in self.shown:
            table.add_row(*self._row_cells(i), key=str(i))
        self._update_library_title()

    def _row_cells(self, i: int) -> tuple:
        t = self.tracks[i]
        playing = i == self.current
        marked = i in self.marked
        if playing:
            st = Text("❚❚" if self.paused else "▶", style=f"bold {GREEN}")
        else:
            st = Text("✓" if marked else "", style=f"bold {WARM}")
        style = f"bold {GREEN}" if playing else (f"bold {WARM}" if marked else TEXT)
        return (
            st,
            Text(t.title, style=style, overflow="ellipsis", no_wrap=True),
            Text(t.artist or "—", style=ACCENT2 if not playing else style, overflow="ellipsis", no_wrap=True),
            Text(fmt_time(t.duration), style=MUTED, justify="right"),
        )

    def _refresh_row(self, i: int | None) -> None:
        if i is None or i not in self.shown:
            return
        table = self.query_one(DataTable)
        cells = self._row_cells(i)
        for key, val in zip(("state", "title", "artist", "dur"), cells):
            try:
                table.update_cell(str(i), key, val)
            except Exception:
                pass

    @on(Input.Changed, "#filter")
    def _filter_changed(self, event: Input.Changed) -> None:
        self._fill_table(event.value)

    @on(Input.Submitted, "#filter")
    def _filter_submitted(self) -> None:
        self.query_one(DataTable).focus()

    @on(DataTable.RowSelected)
    def _row_selected(self, event: DataTable.RowSelected) -> None:
        self.play(int(event.row_key.value))

    # ── playback ─────────────────────────────────────────────────────────────
    def current_track(self) -> Track | None:
        return self.tracks[self.current] if self.current is not None else None

    def is_playing(self) -> bool:
        return self.current is not None and not self.paused and not self.loading

    def current_position(self) -> float:
        if self.loading:
            return 0.0
        if self.is_playing():
            return self.pos + (time.monotonic() - self.pos_stamp)
        return self.pos

    def play(self, i: int) -> None:
        if not self.mpv or not (0 <= i < len(self.tracks)):
            return
        prev = self.current
        self.current = i
        self._schedule_save()
        self.paused = False
        self.pos, self.pos_stamp = 0.0, time.monotonic()
        t = self.tracks[i]
        self.duration = t.duration
        self.live = {}
        self._play_token += 1
        token = self._play_token
        if t.url:
            self.loading = True
            self.mpv.command("stop")
            self.resolve_and_play(t, token)
        else:
            self.loading = False
            self.mpv.command("loadfile", str(t.path), "replace")
            self.mpv.set("pause", False)
            self.load_extras(t, token)
        self._refresh_row(prev)
        self._refresh_row(i)
        self.query_one(TrackInfo).show(t, self.live)
        self.query_one(Spectrum).set_audio(None)

    @work(thread=True, exclusive=True, group="stream")
    def resolve_and_play(self, t: Track, token: int) -> None:
        info = ytdlp_json(t.url)
        if not info or not info.get("url"):
            self.call_from_thread(self._stream_failed, t, token)
            return
        self.call_from_thread(self._start_stream, t, info, token)

    def _stream_failed(self, t: Track, token: int) -> None:
        if token != self._play_token:
            return
        self.loading = False
        self.notify(f"Could not play “{t.title}”.", severity="error", timeout=4)
        self._advance(1, auto=True)

    def _start_stream(self, t: Track, info: dict, token: int) -> None:
        if token != self._play_token:
            return
        t.update_from(track_from_info(info))
        self._schedule_save()
        headers = info.get("http_headers") or {}
        if headers.get("User-Agent"):
            self.mpv.set("user-agent", headers["User-Agent"])
        if headers.get("Referer"):
            self.mpv.set("referrer", headers["Referer"])
        self.mpv.command("loadfile", info["url"], "replace")
        self.mpv.set("pause", False)
        self.loading = False
        self.paused = False
        self.duration = t.duration
        self.pos, self.pos_stamp = 0.0, time.monotonic()
        self.query_one(TrackInfo).show(t, self.live)
        self._refresh_row(self.current)
        live = bool(info.get("is_live"))
        self.load_extras(t, token, stream=None if live else info["url"], headers=headers)

    @work(thread=True, exclusive=True, group="extras")
    def load_extras(self, t: Track, token: int, stream: str | None = None,
                    headers: dict | None = None) -> None:
        if t.url:
            img = fetch_image(t.thumb) if t.thumb else None
            self.call_from_thread(self._apply_cover, img, token)
            pcm = decode_pcm(stream, t.duration, headers) if stream and t.duration else None
        else:
            img = read_cover(t.path)
            if img is None and self.online_covers and t.artist:
                img = artist_photo(t.artist)
            self.call_from_thread(self._apply_cover, img, token)
            pcm = decode_pcm(t.path, t.duration)
        self.call_from_thread(self._apply_pcm, pcm, token)

    def _apply_cover(self, img: Image.Image | None, token: int) -> None:
        if token == self._play_token:
            cover = self.query_one(Cover)
            if img is None:
                cover.show_placeholder()
            else:
                cover.show_image(img)

    def _apply_pcm(self, pcm, token: int) -> None:
        if token == self._play_token:
            self.query_one(Spectrum).set_audio(pcm)

    def _advance(self, step: int, auto: bool = False) -> None:
        if not self.tracks:
            return
        if auto and self.repeat == "one" and self.current is not None:
            self.play(self.current)
            return
        if self.current is None:
            self.play(self.order[0])
            return
        try:
            k = self.order.index(self.current)
        except ValueError:
            k = 0
        k += step
        if k >= len(self.order) or k < 0:
            if self.repeat == "all" or not auto:
                k %= len(self.order)
            else:
                self._stop()
                return
        self.play(self.order[k])

    def _stop(self) -> None:
        prev = self.current
        self.current = None
        self.loading = False
        self.paused = False
        self.pos = 0.0
        self.mpv.command("stop")
        self._refresh_row(prev)
        self.query_one(TrackInfo).show(None, {})
        self.query_one(Cover).show_placeholder()
        self.query_one(Spectrum).set_audio(None)

    # ── mpv events ───────────────────────────────────────────────────────────
    def _mpv_event_from_thread(self, msg: dict) -> None:
        try:
            self.call_from_thread(self._mpv_event, msg)
        except Exception:
            pass

    def _mpv_event(self, msg: dict) -> None:
        ev = msg.get("event")
        if ev == "property-change":
            name, data = msg.get("name"), msg.get("data")
            if name == "time-pos" and data is not None:
                self.pos, self.pos_stamp = float(data), time.monotonic()
            elif name == "pause" and data is not None:
                if bool(data) != self.paused and self.current is not None:
                    self.pos = self.current_position()
                    self.pos_stamp = time.monotonic()
                    self.paused = bool(data)
                    self._refresh_row(self.current)
            elif name == "volume" and data is not None:
                self.volume = float(data)
            elif name == "mute" and data is not None:
                self.muted = bool(data)
            elif name == "duration" and data:
                self.duration = float(data)
            elif name in ("audio-params", "audio-bitrate") and self.current is not None:
                if name == "audio-params" and isinstance(data, dict):
                    self.live["samplerate"] = data.get("samplerate")
                    self.live["channels"] = data.get("channel-count")
                elif name == "audio-bitrate" and data:
                    self.live["bitrate"] = data
                self.query_one(TrackInfo).show(self.current_track(), self.live)
        elif ev == "end-file" and msg.get("reason") == "eof":
            self._advance(1, auto=True)

    # ── actions ──────────────────────────────────────────────────────────────
    def check_action(self, action: str, parameters: tuple) -> bool | None:
        if action in PLAYBACK_ACTIONS or action == "quit":
            if isinstance(self.focused, Input) or isinstance(self.screen, ModalScreen):
                return False
        return True

    def action_toggle_pause(self) -> None:
        if self.current is None:
            table = self.query_one(DataTable)
            if self.shown:
                row = table.cursor_row if table.cursor_row is not None else 0
                self.play(self.shown[min(row, len(self.shown) - 1)])
            return
        self.mpv.command("cycle", "pause")

    def action_next(self) -> None:
        self._advance(1)

    def action_prev(self) -> None:
        if self.current is not None and self.current_position() > 3:
            self.mpv.command("seek", 0, "absolute")
            self.pos, self.pos_stamp = 0.0, time.monotonic()
        else:
            self._advance(-1)

    def action_seek(self, secs: int) -> None:
        if self.current is not None:
            self.mpv.command("seek", secs, "relative")

    def action_volume(self, delta: int) -> None:
        self.mpv.command("add", "volume", delta)
        if self.volume + delta > 130:
            self.mpv.set("volume", 130)

    def action_mute(self) -> None:
        self.mpv.command("cycle", "mute")

    def action_shuffle(self) -> None:
        self.shuffle = not self.shuffle
        self.order = list(range(len(self.tracks)))
        if self.shuffle:
            random.shuffle(self.order)
            if self.current is not None:
                self.order.remove(self.current)
                self.order.insert(0, self.current)
        self.notify("Shuffle on" if self.shuffle else "Shuffle off", timeout=1.5)

    def action_repeat(self) -> None:
        self.repeat = {"off": "all", "all": "one", "one": "off"}[self.repeat]
        label = {"off": "Repeat off", "all": "Repeat all", "one": "Repeat one"}
        self.notify(label[self.repeat], timeout=1.5)

    def action_focus_filter(self) -> None:
        self.query_one("#filter", Input).focus()

    def action_clear_filter(self) -> None:
        f = self.query_one("#filter", Input)
        if f.value:
            f.value = ""
        self.query_one(DataTable).focus()

    # ── removing from the list (files on disk are never touched) ─────────────
    def _cursor_track(self) -> int | None:
        table = self.query_one(DataTable)
        if not self.shown or table.cursor_row is None:
            return None
        return self.shown[min(table.cursor_row, len(self.shown) - 1)]

    def action_mark(self) -> None:
        i = self._cursor_track()
        if i is None:
            return
        self.marked.symmetric_difference_update({i})
        self._refresh_row(i)
        table = self.query_one(DataTable)
        table.move_cursor(row=min(table.cursor_row + 1, len(self.shown) - 1))

    def action_remove(self) -> None:
        targets = set(self.marked) or ({self._cursor_track()} - {None})
        if targets:
            self._remove_tracks(targets)

    def action_clear(self) -> None:
        if not self.tracks:
            return
        n = len(self.tracks)

        def done(ok: bool | None) -> None:
            if ok:
                self.workers.cancel_group(self, "scan")
                self._remove_tracks(set(range(len(self.tracks))), cleared=True)

        self.push_screen(ConfirmDialog(
            "Clear the list?",
            f"This removes all {n} tracks from the list. Your files stay on the disk.",
            yes="Clear"), done)

    @on(Button.Pressed, "#clear-btn")
    def _clear_button(self) -> None:
        self.action_clear()

    def _remove_tracks(self, idxs: set[int], cleared: bool = False) -> None:
        playing = self.current
        next_old = None
        if playing in idxs:
            k = self.order.index(playing) if playing in self.order else -1
            after = self.order[k + 1:] + (self.order[:k] if self.repeat == "all" else [])
            next_old = next((j for j in after if j not in idxs), None)
            if next_old is None or self.paused:
                self._stop()
                next_old = None
            else:
                self.current = None
        keep = [i for i in range(len(self.tracks)) if i not in idxs]
        remap = {old: new for new, old in enumerate(keep)}
        table = self.query_one(DataTable)
        row = table.cursor_row or 0
        self.tracks = [self.tracks[i] for i in keep]
        self.order = [remap[i] for i in self.order if i in remap]
        self.marked = set()
        if self.current is not None:
            self.current = remap.get(self.current)
        self._fill_table(self.query_one("#filter", Input).value)
        if self.shown:
            table.move_cursor(row=min(row, len(self.shown) - 1))
        if next_old is not None:
            self.play(remap[next_old])
        self._update_totals()
        self._schedule_save()
        n = len(idxs)
        self.notify("List cleared. Press a to add music." if cleared else
                    f"Removed {n} track{'s' if n != 1 else ''} from the list.", timeout=3)

    # ── adding music ─────────────────────────────────────────────────────────
    def action_add(self) -> None:
        self.push_screen(AddDialog(), self._handle_add)

    @on(Button.Pressed, "#add-btn")
    def _add_button(self) -> None:
        self.action_add()

    def _handle_add(self, value: str | None) -> None:
        if not value:
            return
        paths: list[Path] = []
        for item in (line.strip() for line in value.splitlines()):
            if not item:
                continue
            if is_link(item):
                self.add_link(item)
                continue
            p = Path(item.strip("'\"")).expanduser()
            if p.exists():
                paths.append(p.resolve())
            else:
                self.notify(f"Not found: {item}", severity="error", timeout=4)
        if paths:
            self.add_paths(paths)

    def _play_if_idle(self, first: int) -> None:
        if self.current is None and first < len(self.tracks):
            self.play(first)

    def _added(self, n: int, what: str, already: int = 0) -> None:
        self._library_ready()
        if n:
            msg = f"Added {n} track{'s' if n != 1 else ''} from {what}."
            if already:
                msg += f" {already} {'was' if already == 1 else 'were'} already in the list."
            self.notify(msg, timeout=3)
        elif already:
            self.notify(f"{what} is already in the list." if already == 1
                        else f"All {already} tracks from {what} are already in the list.", timeout=3)
        else:
            self.notify(f"Nothing playable found in {what}.", severity="warning", timeout=3)

    @work(thread=True, group="add")
    def add_paths(self, paths: list[Path]) -> None:
        files: list[Path] = []
        for src in paths:
            if src.is_file():
                files.append(src)
            elif src.is_dir():
                for root, dirs, names in os.walk(src):
                    dirs[:] = sorted(d for d in dirs if not d.startswith("."))
                    files += [Path(root) / n for n in sorted(names) if Path(n).suffix.lower() in AUDIO_EXT]
        have = {t.path.resolve(): i for i, t in enumerate(self.tracks) if t.path}
        files = list(dict.fromkeys(f.resolve() for f in files))
        already = [have[f] for f in files if f in have]
        files = [f for f in files if f not in have]
        first = len(self.tracks)
        tracks = [t for t in (read_track(f) for f in files) if t]
        single = len(paths) == 1 and paths[0].is_file()
        if tracks:
            self.call_from_thread(self._add_tracks, tracks, f"Added {len(tracks)}")
            # one song picked by hand plays right away; folders join the queue
            self.call_from_thread(self.play if single else self._play_if_idle, first)
        elif already and (single or self.current is None):
            self.call_from_thread(self.play, already[0])
        label = paths[0].name if len(paths) == 1 else f"{len(paths)} items"
        self.call_from_thread(self._added, len(tracks), label, len(already))

    @work(thread=True, group="add")
    def add_link(self, url: str) -> None:
        if not ytdlp_cmd():
            self.call_from_thread(self.notify, "Links need yt-dlp:  pip install yt-dlp", severity="error")
            return
        self.call_from_thread(self.notify, "Opening link…", timeout=2)
        first = len(self.tracks)
        started = False

        def on_batch(batch: list[Track]) -> None:
            nonlocal started
            self.call_from_thread(self._add_tracks, batch, "Loading link…")
            if not started:
                started = True
                self.call_from_thread(self._play_if_idle, first)

        try:
            n = resolve_link(url, on_batch)
        except Exception as exc:
            self.call_from_thread(self.notify, f"Could not open the link: {exc}", severity="error", timeout=5)
            return
        site = site_of(url) or "the link"
        self.call_from_thread(self._added, n, site)

    def on_unmount(self) -> None:
        self.save_now()
        if self.mpv:
            self.mpv.close()


MINI_LABELS = {"toggle_pause": "Pause", "next": "Next", "prev": "Prev", "volume(5)": "Volume",
               "shuffle": "Shuffle", "add": "Add", "quit": "Quit"}
MINI_KEYS = {"volume(5)": "+/-"}


class MiniPlayer(Groovetty):
    """Compact mode: no library, just the current track and the controls."""

    CSS = f"""
    Screen {{ background: {BG}; color: {TEXT}; }}
    .panel {{
        border: round {BORDER};
        border-title-color: {ACCENT};
        border-title-style: bold;
        border-subtitle-color: {MUTED};
        background: {PANEL};
    }}
    #nowplaying {{ height: 14; padding: 1 2; margin: 1 1 0 1; }}
    #cover {{ width: 20; height: 10; }}
    #info {{ width: 1fr; padding: 0 0 0 3; }}
    #spectrum {{ width: 24; height: 10; }}
    #controls {{ height: 1; margin: 1 2; }}
    #transport {{ height: 1; width: 1fr; }}
    #add-btn {{
        height: 1; min-width: 9; border: none; padding: 0 1; margin: 0 0 0 2;
        background: #1d2433; color: {ACCENT}; text-style: bold;
    }}
    #add-btn:hover {{ background: #283457; }}
    #add-btn:focus {{ background: #283457; text-style: bold; }}
    Footer {{ background: #11151d; }}
    Footer FooterKey .footer-key--key {{ background: #1d2433; color: {ACCENT}; }}
    Footer FooterKey .footer-key--description {{ color: {MUTED}; }}
    """

    BINDINGS = [
        Binding(b.key, b.action, MINI_LABELS.get(b.action, b.description),
                show=b.show and b.action in MINI_LABELS,
                key_display=MINI_KEYS.get(b.action, b.key_display), priority=b.priority)
        for b in Groovetty.BINDINGS if b.action not in ("mark", "remove", "clear")
    ]

    def compose(self) -> ComposeResult:
        with Horizontal(id="nowplaying", classes="panel"):
            yield Cover(20, 10, id="cover")
            yield TrackInfo(compact=True, id="info")
            yield Spectrum(bar_w=1, id="spectrum")
        with Horizontal(id="controls"):
            yield Transport(compact=True, id="transport")
            yield Button("＋ Add", id="add-btn")
        yield Footer()

    def _setup_ui(self) -> None:
        self.query_one("#nowplaying").border_title = "Now playing"
        self.query_one(TrackInfo).show(None, {})

    def _set_info(self, info: str) -> None:
        self.query_one("#nowplaying").border_subtitle = info

    def _track_counter(self) -> str:
        if self.current is None or not self.order:
            return f"{len(self.tracks)} tracks"
        try:
            k = self.order.index(self.current) + 1
        except ValueError:
            k = 1
        return f"{k} / {len(self.tracks)}"

    def _add_tracks(self, batch: list[Track], info: str) -> None:
        start = len(self.tracks)
        self.tracks.extend(batch)
        new = list(range(start, len(self.tracks)))
        if self.shuffle:
            for i in new:
                self.order.insert(random.randint(1 if self.order else 0, len(self.order)), i)
        else:
            self.order.extend(new)
        if self.current is None and self.tracks and self.mpv:
            resume = self._resume if self._resume is not None and self._resume < len(self.tracks) else None
            self.play(resume if resume is not None else self.order[0])
        self._set_info(self._track_counter())
        self._schedule_save()

    def _library_ready(self) -> None:
        self._set_info(self._track_counter())
        self._nothing_found_note()

    def _show_resume(self, i: int) -> None:
        pass

    def play(self, i: int) -> None:
        super().play(i)
        self._set_info(self._track_counter())

    def on_resize(self) -> None:
        pass

    def _fit_columns(self) -> None:
        pass

    def _refresh_row(self, i: int | None) -> None:
        pass

    def action_focus_filter(self) -> None:
        pass

    def action_clear_filter(self) -> None:
        pass

    def action_toggle_pause(self) -> None:
        if self.current is None:
            if self.order:
                self.play(self.order[0])
            return
        self.mpv.command("cycle", "pause")


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="groovetty", description="Groovetty — a music player for the terminal.")
    parser.add_argument("items", nargs="*",
                        help="audio files, folders or YouTube/Bandcamp links (default: your Music folder)")
    parser.add_argument("-m", "--mini", action="store_true", help="compact mode: no library")
    parser.add_argument("--no-online-covers", action="store_true",
                        help="don't look up artist photos online (Deezer) for tracks without a cover")
    parser.add_argument("--cover", choices=list(COVER_STYLES), default="equalizer",
                        help="artwork shown when a track has no cover (default: equalizer)")
    args = parser.parse_args()
    if not shutil.which("mpv"):
        sys.exit("mpv is required:  sudo apt install mpv")
    links = [a for a in args.items if is_link(a)]
    sources = [Path(a).expanduser().resolve() for a in args.items if not is_link(a)]
    saved = None
    if not args.items:  # no items: the list from last time, or the Music folder the first time
        saved = load_saved_list()
        sources = [] if saved is not None else [default_music_dir()]
    missing = [s for s in sources if not s.exists()]
    if missing:
        sys.exit("Not found: " + ", ".join(map(str, missing)))
    global GRAPHICS_WIDGET
    GRAPHICS_WIDGET = detect_graphics(force=os.environ.get("GROOVETTY_GRAPHICS") == "1")
    app_cls = MiniPlayer if args.mini else Groovetty
    app_cls(sources, links, args.cover, not args.no_online_covers, saved).run()


if __name__ == "__main__":
    main()
