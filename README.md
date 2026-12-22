# Terminal Audio

A music player for the terminal, made for Debian with GNOME. It has a music library,
true-color cover art, detailed track info and a real-time spectrum analyzer.

![Terminal Audio](screenshots/player.svg)

### Compact mode

```bash
terminal-audio --mini
```

There's no library in this mode, just the cover art, track details, the spectrum and the
controls in a small window (about 90×18). It starts playing your folder as soon as it opens.

![Terminal Audio Mini](screenshots/mini.svg)

## Features

- Library that loads in the background, with search by title, artist or album
- Cover art from the file's embedded tags or a `cover.jpg`/`folder.jpg` file next to it, with a vinyl record as the fallback
- Track details: title, artist, album, year, genre, format, bitrate, sample rate, bit depth and channels
- Spectrum analyzer synced with playback
- Click the progress bar to seek
- Shuffle, repeat all and repeat one
- Launchers in the GNOME applications menu

## Requirements

- Debian (or any distro with `apt`) and Python 3.10+
- `mpv` and `ffmpeg`. If they're missing, the installer installs them with `apt`

## Install

```bash
git clone https://github.com/dnlgalleguillos/terminal-audio.git
cd terminal-audio
./install.sh
```

The installer creates a virtual environment and adds the `terminal-audio` command
to `~/.local/bin`. It also adds two launchers to the GNOME menu: **Terminal Audio** and
**Terminal Audio Mini**.

## Usage

```bash
terminal-audio                          # plays your Music folder
terminal-audio ~/path/to/folder song.flac
terminal-audio --mini                   # compact mode (or -m)
```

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
| `/` | Search (`Esc` clears it) |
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
