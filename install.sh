#!/usr/bin/env bash
# Installs Terminal Audio for the current user (Debian / GNOME).
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if ! command -v mpv >/dev/null || ! command -v ffmpeg >/dev/null; then
  echo "→ Installing mpv and ffmpeg (requires sudo)…"
  sudo apt install -y mpv ffmpeg python3-venv
fi

echo "→ Creating virtual environment…"
python3 -m venv "$DIR/.venv"
"$DIR/.venv/bin/pip" install -q --upgrade pip
"$DIR/.venv/bin/pip" install -q -r "$DIR/requirements.txt"

echo "→ Creating command ~/.local/bin/terminal-audio…"
mkdir -p "$HOME/.local/bin"
cat > "$HOME/.local/bin/terminal-audio" <<SH
#!/usr/bin/env bash
exec "$DIR/.venv/bin/python" "$DIR/terminal_audio.py" "\$@"
SH
chmod +x "$HOME/.local/bin/terminal-audio"

echo "→ Adding launchers to the GNOME applications menu…"
mkdir -p "$HOME/.local/share/applications"
cat > "$HOME/.local/share/applications/terminal-audio.desktop" <<DESK
[Desktop Entry]
Type=Application
Name=Terminal Audio
Comment=Music player for the terminal
Exec=gnome-terminal --title="Terminal Audio" --geometry=150x42 -- $HOME/.local/bin/terminal-audio
Icon=audio-x-generic
Terminal=false
Categories=AudioVideo;Audio;Player;
DESK

cat > "$HOME/.local/share/applications/terminal-audio-mini.desktop" <<DESK
[Desktop Entry]
Type=Application
Name=Terminal Audio Mini
Comment=Compact music player for the terminal
Exec=gnome-terminal --title="Terminal Audio Mini" --geometry=90x18 -- $HOME/.local/bin/terminal-audio --mini
Icon=audio-x-generic
Terminal=false
Categories=AudioVideo;Audio;Player;
DESK

echo
echo "✓ Done. Run:  terminal-audio            (uses your Music folder)"
echo "         or:  terminal-audio ~/path/to/folder song.mp3"
echo "  Compact mode:  terminal-audio --mini [folder or files]"
case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) echo "  (open a new terminal so ~/.local/bin is on your PATH)";; esac
echo
echo "Optional: 'sudo apt install mpv-mpris' to control playback from the"
echo "GNOME top bar and with your keyboard's media keys."
