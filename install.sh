#!/usr/bin/env bash
# Sets up Gist: Python environment, the background recorder service, and the app launcher.
set -euo pipefail
cd "$(dirname "$0")"
APP="$PWD"
python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q faster-whisper anthropic
mkdir -p ~/.config/systemd/user ~/.local/share/applications
rm -f ~/.local/bin/mom   # the old command-line tool; the app replaces it

cat > ~/.config/systemd/user/meeting-mom.service <<UNIT
[Unit]
Description=Gist recorder (serves the Gist app)
After=pulseaudio.service pipewire-pulse.service

[Service]
ExecStart=$APP/.venv/bin/python $APP/mom.py daemon
Environment=PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin
Restart=on-failure
RestartSec=5
KillMode=process

[Install]
WantedBy=default.target
UNIT

cat > ~/.local/share/applications/meeting-mom.desktop <<DESK
[Desktop Entry]
Type=Application
Name=Gist
Comment=Record calls and write the minutes (MOM)
Exec=/usr/bin/python3 $APP/app.py
Icon=audio-input-microphone
Terminal=false
Categories=Office;AudioVideo;
StartupWMClass=com.local.MeetingMOM
DESK

systemctl --user daemon-reload
systemctl --user enable --now meeting-mom
systemctl --user restart meeting-mom
echo "Done. Open Gist from your app menu."
