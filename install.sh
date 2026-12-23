#!/usr/bin/env bash
# Installs Groovetty for the current user (Debian / GNOME).
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if ! command -v mpv >/dev/null || ! command -v ffmpeg >/dev/null || ! command -v node >/dev/null; then
  echo "→ Installing mpv, ffmpeg and Node.js (requires sudo)…"
  echo "  (Node.js lets yt-dlp read YouTube links)"
  sudo apt install -y mpv ffmpeg nodejs python3-venv zenity
fi

echo "→ Creating virtual environment…"
python3 -m venv "$DIR/.venv"
"$DIR/.venv/bin/pip" install -q --upgrade pip
"$DIR/.venv/bin/pip" install -q -r "$DIR/requirements.txt"

# Remove launchers from the old "Terminal Audio" name, if present
rm -f "$HOME/.local/bin/terminal-audio" \
      "$HOME/.local/share/applications/terminal-audio.desktop" \
      "$HOME/.local/share/applications/terminal-audio-mini.desktop"

echo "→ Creating command ~/.local/bin/groovetty…"
mkdir -p "$HOME/.local/bin"
cat > "$HOME/.local/bin/groovetty" <<SH
#!/usr/bin/env bash
exec "$DIR/.venv/bin/python" "$DIR/groovetty.py" "\$@"
SH
chmod +x "$HOME/.local/bin/groovetty"

echo "→ Adding launchers to the GNOME applications menu…"
mkdir -p "$HOME/.local/share/applications"
cat > "$HOME/.local/share/applications/groovetty.desktop" <<DESK
[Desktop Entry]
Type=Application
Name=Groovetty
Comment=Music player for the terminal
Exec=gnome-terminal --title="Groovetty" --geometry=150x42 -- $HOME/.local/bin/groovetty
Icon=audio-x-generic
Terminal=false
Categories=AudioVideo;Audio;Player;
DESK

cat > "$HOME/.local/share/applications/groovetty-mini.desktop" <<DESK
[Desktop Entry]
Type=Application
Name=Groovetty Mini
Comment=Compact music player for the terminal
Exec=gnome-terminal --title="Groovetty Mini" --geometry=90x18 -- $HOME/.local/bin/groovetty --mini
Icon=audio-x-generic
Terminal=false
Categories=AudioVideo;Audio;Player;
DESK

echo
echo "✓ Done. Run:  groovetty            (uses your Music folder)"
echo "         or:  groovetty ~/path/to/folder song.mp3"
echo "  Compact mode:  groovetty --mini [folder or files]"
case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) echo "  (open a new terminal so ~/.local/bin is on your PATH)";; esac
echo
echo "Optional: 'sudo apt install mpv-mpris' to control playback from the"
echo "GNOME top bar and with your keyboard's media keys."
