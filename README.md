# Groovetty

A music player for the terminal, made for Debian with GNOME. It has a music library,
true-color cover art, detailed track info and a real-time spectrum analyzer.

![Groovetty](screenshots/player.svg)

### Compact mode

```bash
groovetty --mini
```

There's no library in this mode, just the cover art, track details, the spectrum and the
controls in a small window (about 90×20). It starts playing your folder as soon as it opens.

![Groovetty Mini](screenshots/mini.svg)

## Add music and play links

Press `a`, or click **＋ Add** in compact mode, and enter one of these:

- a file or a folder from your computer (**Browse…** opens the GNOME file picker)
- a **YouTube** link: a video, a playlist or a whole channel
- a **Bandcamp** link: a track, an album or an artist page

You can also pass links on the command line:

```bash
groovetty --mini https://www.youtube.com/watch?v=…
groovetty --mini https://artist.bandcamp.com/album/…
```

Links are opened with [yt-dlp](https://github.com/yt-dlp/yt-dlp), which the installer adds.
Groovetty shows the title, the artist, the thumbnail as cover art, the audio format and the
spectrum, as it does for local files. It reads up to 100 tracks from a playlist or channel.

![Playing a YouTube link](screenshots/mini-youtube.svg)

## Real cover photos in Kitty

In terminals that can show images, Groovetty shows the cover, the artist photo or the video
thumbnail as a real picture. It works with [Kitty](https://sw.kovidgoyal.net/kitty/), and also
with WezTerm, foot and Konsole. In other terminals, such as GNOME Terminal, the picture is drawn
with block characters instead.

```bash
sudo apt install kitty
./install.sh        # the GNOME menu launchers now open Groovetty in Kitty
```

## Cover art when a track has none

If a track has no cover art of its own (embedded, or a `cover.jpg` next to it), Groovetty
shows a **photo of the artist** from [Deezer](https://www.deezer.com)'s public search. It only
uses the photo when the name Deezer finds matches the track's artist, and it saves the photos
in `~/.cache/groovetty/artists` so each artist is looked up once. To look up the photos,
Groovetty sends the artist's name to Deezer; turn this off with `--no-online-covers`.

When there's no photo either, it draws one of these:

```bash
groovetty --cover equalizer   # default
groovetty --cover note
groovetty --cover cassette
groovetty --cover vinyl
```

| Equalizer (default) | Note | Cassette |
|---|---|---|
| ![Equalizer](screenshots/cover-equalizer.svg) | ![Note](screenshots/cover-note.svg) | ![Cassette](screenshots/cover-cassette.svg) |

## Features

- Library that loads in the background, with search by title, artist or album
- Cover art from the file's embedded tags or a `cover.jpg`/`folder.jpg` file next to it, then a photo of the artist, then built-in artwork
- Track details: title, artist, album, year, genre, format, bitrate, sample rate, bit depth and channels
- Spectrum analyzer synced with playback
- Click the progress bar to seek
- Shuffle, repeat all and repeat one
- Launchers in the GNOME applications menu

## Requirements

- Debian (or any distro with `apt`) and Python 3.10+
- `mpv`, `ffmpeg` and Node.js. If they're missing, the installer installs them with `apt`

## Install

```bash
git clone https://github.com/dnlgalleguillos/groovetty.git
cd groovetty
./install.sh
```

The installer creates a virtual environment and adds the `groovetty` command
to `~/.local/bin`. It also adds two launchers to the GNOME menu: **Groovetty** and
**Groovetty Mini**.

## Usage

```bash
groovetty                          # your list from last time (your Music folder the first time)
groovetty ~/path/to/folder song.flac   # starts a new list with these
groovetty --mini                   # compact mode (or -m)
```

Groovetty remembers your list between sessions: what you add, remove or clear stays that way,
and the track you were listening to is picked again (Groovetty Mini plays it right away).
The list is saved in `~/.local/state/groovetty/playlist.json`. Files you deleted or moved are
left out. To start over from a folder, open it: `groovetty ~/Music`.

## Keys

| Key | Action |
|---|---|
| `Enter` | Play the selected track |
| `Space` | Play / Pause |
| `n` / `p` | Next / Previous |
| `←` `→` | Seek back / forward 5 s (`Shift` for 30 s) |
| `+` `-` | Volume |
| `m` | Mute |
| `s` | Shuffle |
| `r` | Repeat: off → all → one |
| `a` | Add files, folders or links |
| `/` | Search (`Esc` clears it) |
| `x` | Mark the track under the cursor (full player) |
| `Del` | Remove the marked tracks, or the one under the cursor, from the list |
| `c` / **Clear** | Empty the whole list, after asking (files on disk are never deleted) |
| `q` | Quit |

## Supported formats

MP3, FLAC, OGG, Opus, M4A/AAC, ALAC, WAV, AIFF, WMA, APE, WavPack, and MP4/WebM/3GP (audio only).

## GNOME media keys (optional)

```bash
sudo apt install mpv-mpris
```

With this package you can control playback from the GNOME top bar and with your keyboard's media keys.

## How it works

- **[mpv](https://mpv.io)** plays the audio. The app controls it through its JSON IPC socket.
- **[Textual](https://textual.textualize.io)** draws the interface.
- **[mutagen](https://mutagen.readthedocs.io)** reads the tags.
- **[Pillow](https://python-pillow.org)** turns the cover art into half-block characters.
- **numpy** and **ffmpeg** produce the spectrum: ffmpeg decodes the audio and numpy runs an FFT on it.

## License

[MIT](LICENSE)
