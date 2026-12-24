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

# Kitty shows real cover photos; GNOME Terminal shows them drawn with blocks.
term_cmd() {  # title, columns, rows
  if command -v kitty >/dev/null; then
    echo "kitty --title=\"$1\" -o remember_window_size=no -o initial_window_width=${2}c -o initial_window_height=${3}c"
  else
    echo "gnome-terminal --title=\"$1\" --geometry=${2}x${3} --"
  fi
}

echo "→ Adding launchers to the GNOME applications menu…"
mkdir -p "$HOME/.local/share/applications"
cat > "$HOME/.local/share/applications/groovetty.desktop" <<DESK
[Desktop Entry]
Type=Application
Name=Groovetty
Comment=Music player for the terminal
Exec=$(term_cmd Groovetty 150 42) $HOME/.local/bin/groovetty
Icon=audio-x-generic
Terminal=false
Categories=AudioVideo;Audio;Player;
DESK

cat > "$HOME/.local/share/applications/groovetty-mini.desktop" <<DESK
[Desktop Entry]
Type=Application
Name=Groovetty Mini
Comment=Compact music player for the terminal
Exec=$(term_cmd "Groovetty Mini" 90 20) $HOME/.local/bin/groovetty --mini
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
command -v wl-paste >/dev/null || echo "Tip: 'sudo apt install wl-clipboard' lets Ctrl+V paste links (Ctrl+Shift+V always works)."
command -v kitty >/dev/null || echo "Tip: 'sudo apt install kitty' and run ./install.sh again to see real cover photos."
echo "Optional: 'sudo apt install mpv-mpris' to control playback from the"
echo "GNOME top bar and with your keyboard's media keys."
