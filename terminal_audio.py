#!/usr/bin/env python3
"""
Terminal Audio — a music player for the terminal.

Uses mpv as the audio engine (controlled over IPC), mutagen to read
metadata, Pillow to draw the cover art and numpy + ffmpeg for the
real-time spectrum analyzer.

Usage:
    terminal-audio [--mini] [file_or_folder ...]

    --mini, -m   compact mode: no library, just the current track
"""
from __future__ import annotations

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
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np
from mutagen import File as MutagenFile
from PIL import Image, ImageDraw
from rich.table import Table
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widget import Widget
from textual.widgets import DataTable, Footer, Input, Static

APP_NAME = "TERMINAL AUDIO"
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
        self.sock_path = os.path.join(tempfile.gettempdir(), f"terminal-audio-{os.getpid()}.sock")
        if os.path.exists(self.sock_path):
            os.unlink(self.sock_path)
        self.proc = subprocess.Popen(
            [
                "mpv", "--idle=yes", "--no-video", "--no-terminal", "--audio-display=no",
                "--volume=70", "--gapless-audio=weak", "--keep-open=no",
                f"--input-ipc-server={self.sock_path}",
                *([f"--ao={os.environ['TERMINAL_AUDIO_AO']}"] if os.environ.get("TERMINAL_AUDIO_AO") else []),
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
    path: Path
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

    @property
    def search_blob(self) -> str:
        return f"{self.title} {self.artist} {self.album} {self.path.name}".lower()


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


def image_to_text(img: Image.Image, cols: int, rows: int) -> Text:
    """Converts an image to true-color ▀ blocks (2 pixels per cell)."""
    w, h = img.size
    s = min(w, h)
    img = img.crop(((w - s) // 2, (h - s) // 2, (w - s) // 2 + s, (h - s) // 2 + s))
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


def decode_pcm(path: Path, duration: float) -> tuple[np.ndarray, int] | None:
    """Decodes the audio to mono PCM for the spectrum analyzer."""
    if not shutil.which("ffmpeg"):
        return None
    sr = 22050 if duration < 20 * 60 else 11025
    try:
        out = subprocess.run(
            ["ffmpeg", "-v", "quiet", "-nostdin", "-i", str(path), "-vn", "-ac", "1",
             "-ar", str(sr), "-f", "s16le", "-"],
            capture_output=True, timeout=120,
        )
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


class Cover(Static):
    def __init__(self, cols: int = 32, rows: int = 16, **kw):
        super().__init__(**kw)
        self.COLS, self.ROWS = cols, rows

    def on_mount(self) -> None:
        self.show_image(placeholder_cover())

    def show_image(self, img: Image.Image) -> None:
        self.update(image_to_text(img, self.COLS, self.ROWS))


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

        head = Text()
        head.append(t.title + "\n", style=f"bold {TEXT}")
        head.append(t.artist or "Unknown artist", style=f"{ACCENT2}")
        head.append("\n")
        alb = t.album or "Unknown album"
        head.append(alb, style=f"italic {MUTED}")
        if t.year:
            head.append(f"  ·  {t.year}", style=MUTED)
        head.append("\n")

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
            grid.add_row("Genre", t.genre or "—")
            from rich.console import Group
            self.update(Group(head, grid))
            return

        grid.add_row("Genre", t.genre or "—")
        grid.add_row("Track", t.track_no or "—")
        grid.add_row("Duration", fmt_time(t.duration or live.get("duration")))
        grid.add_row("Format", fmt)
        grid.add_row("Audio", "  ·  ".join(quality))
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
        app: TerminalAudio = self.app  # type: ignore[assignment]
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
        app: TerminalAudio = self.app  # type: ignore[assignment]
        w = self.size.width
        t = app.current_track()
        pos = app.current_position()
        dur = app.duration or (t.duration if t else 0)

        left = Text()
        if t is None:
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
        app: TerminalAudio = self.app  # type: ignore[assignment]
        w = self.size.width
        t = app.current_track()
        pos = app.current_position()
        dur = app.duration or (t.duration if t else 0)

        # Line 1
        l1 = Text()
        if t is None:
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
        app: TerminalAudio = self.app  # type: ignore[assignment]
        on_bar = event.y == 0 if self.compact else event.y >= 1
        if on_bar and app.current_track() and app.duration:
            frac = (event.x - self.bar_x0) / max(1, self.bar_w)
            if 0 <= frac <= 1:
                app.mpv.command("seek", frac * 100, "absolute-percent")


# ──────────────────────────────────────────────────────────────────────────────
# Application
# ──────────────────────────────────────────────────────────────────────────────
PLAYBACK_ACTIONS = {
    "toggle_pause", "next", "prev", "seek", "volume", "mute", "shuffle", "repeat",
}


class TerminalAudio(App):
    TITLE = "Terminal Audio"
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
    #filter {{
        height: 1; border: none; padding: 0 1; margin: 0 0 1 0;
        background: #151b26; color: {TEXT};
    }}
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
        Binding("escape", "clear_filter", "Clear", show=False),
        Binding("q", "quit", "Quit", priority=True),
    ]

    def __init__(self, sources: list[Path]):
        super().__init__()
        self.sources = sources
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
                    yield Input(placeholder="🔍  Search title, artist or album…  ( / )", id="filter")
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
        self.scan_library()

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
        for i, f in enumerate(files, 1):
            t = read_track(f)
            if t:
                batch.append(t)
            if len(batch) >= 20 or i == len(files):
                self.call_from_thread(self._add_tracks, batch, f"Scanning… {i}/{len(files)}")
                batch = []
        self.call_from_thread(self._library_ready)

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

    def _library_ready(self) -> None:
        total = sum(t.duration for t in self.tracks)
        h, m = divmod(int(total) // 60, 60)
        self._set_info(f"{len(self.tracks)} tracks  ·  {h} h {m:02d} min")
        self.query_one("#library").border_subtitle = ", ".join(str(s) for s in self.sources)[:60]
        if not self.tracks:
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
        st = Text("❚❚" if playing and self.paused else "▶" if playing else "", style=f"bold {GREEN}")
        style = f"bold {GREEN}" if playing else TEXT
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
        return self.current is not None and not self.paused

    def current_position(self) -> float:
        if self.is_playing():
            return self.pos + (time.monotonic() - self.pos_stamp)
        return self.pos

    def play(self, i: int) -> None:
        if not self.mpv or not (0 <= i < len(self.tracks)):
            return
        prev = self.current
        self.current = i
        self.paused = False
        self.pos, self.pos_stamp = 0.0, time.monotonic()
        t = self.tracks[i]
        self.duration = t.duration
        self.live = {}
        self.mpv.command("loadfile", str(t.path), "replace")
        self.mpv.set("pause", False)
        self._refresh_row(prev)
        self._refresh_row(i)
        self.query_one(TrackInfo).show(t, self.live)
        self.query_one(Spectrum).set_audio(None)
        self._play_token += 1
        self.load_extras(t, self._play_token)

    @work(thread=True, exclusive=True, group="extras")
    def load_extras(self, t: Track, token: int) -> None:
        img = read_cover(t.path) or placeholder_cover()
        self.call_from_thread(self._apply_cover, img, token)
        pcm = decode_pcm(t.path, t.duration)
        self.call_from_thread(self._apply_pcm, pcm, token)

    def _apply_cover(self, img: Image.Image, token: int) -> None:
        if token == self._play_token:
            self.query_one(Cover).show_image(img)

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
        self.paused = False
        self.pos = 0.0
        self.mpv.command("stop")
        self._refresh_row(prev)
        self.query_one(TrackInfo).show(None, {})
        self.query_one(Cover).show_image(placeholder_cover())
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
            if isinstance(self.focused, Input):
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

    def on_unmount(self) -> None:
        if self.mpv:
            self.mpv.close()


MINI_LABELS = {"toggle_pause": "Pause", "next": "Next", "prev": "Prev", "volume(5)": "Volume",
               "shuffle": "Shuffle", "repeat": "Repeat", "quit": "Quit"}
MINI_KEYS = {"volume(5)": "+/-"}


class MiniPlayer(TerminalAudio):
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
    #nowplaying {{ height: 12; padding: 1 2; margin: 1 1 0 1; }}
    #cover {{ width: 16; height: 8; }}
    #info {{ width: 1fr; padding: 0 0 0 3; }}
    #spectrum {{ width: 24; height: 8; }}
    #transport {{ height: 1; margin: 1 2; }}
    Footer {{ background: #11151d; }}
    Footer FooterKey .footer-key--key {{ background: #1d2433; color: {ACCENT}; }}
    Footer FooterKey .footer-key--description {{ color: {MUTED}; }}
    """

    BINDINGS = [
        Binding(b.key, b.action, MINI_LABELS.get(b.action, b.description),
                show=b.show and b.action in MINI_LABELS,
                key_display=MINI_KEYS.get(b.action, b.key_display), priority=b.priority)
        for b in TerminalAudio.BINDINGS
    ]

    def compose(self) -> ComposeResult:
        with Horizontal(id="nowplaying", classes="panel"):
            yield Cover(16, 8, id="cover")
            yield TrackInfo(compact=True, id="info")
            yield Spectrum(bar_w=1, id="spectrum")
        yield Transport(compact=True, id="transport")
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
            self.play(self.order[0])
        self._set_info(self._track_counter())

    def _library_ready(self) -> None:
        self._set_info(self._track_counter())
        if not self.tracks:
            self.notify("No audio files found.", severity="warning")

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
    if not shutil.which("mpv"):
        sys.exit("mpv is required:  sudo apt install mpv")
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    if any(a in ("-h", "--help") for a in sys.argv[1:]):
        print(__doc__)
        return
    sources = [Path(a).expanduser().resolve() for a in args] or [default_music_dir()]
    missing = [s for s in sources if not s.exists()]
    if missing:
        sys.exit("Not found: " + ", ".join(map(str, missing)))
    mini = any(a in ("-m", "--mini") for a in sys.argv[1:])
    (MiniPlayer if mini else TerminalAudio)(sources).run()


if __name__ == "__main__":
    main()
