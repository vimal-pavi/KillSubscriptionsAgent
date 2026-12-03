#!/usr/bin/env bash
# Install KillSubs on Linux (incl. Raspberry Pi OS) or macOS, as your normal user.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd)"
command -v python3 >/dev/null || { echo "python3 (3.11+) is required"; exit 1; }
python3 - <<'PY' || { echo "Python 3.11+ required"; exit 1; }
import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)
PY
python3 -m venv .venv
.venv/bin/pip install --upgrade pip >/dev/null
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install -e . --no-deps
umask 077
[ -f .env ] || .venv/bin/killsubs init
chmod 600 .env
.venv/bin/killsubs doctor || true

case "$(uname -s)" in
  Linux)
    mkdir -p ~/.config/systemd/user
    sed "s#__ROOT__#${ROOT}#g" deploy/killsubs.service > ~/.config/systemd/user/killsubs.service
    systemctl --user daemon-reload
    systemctl --user enable --now killsubs
    # keep running after logout / start at boot without login
    sudo loginctl enable-linger "$USER" || echo "Run 'sudo loginctl enable-linger $USER' so it starts at boot."
    echo "Running. Logs: journalctl --user -u killsubs -f"
    ;;
  Darwin)
    mkdir -p ~/Library/LaunchAgents
    sed "s#__ROOT__#${ROOT}#g" deploy/com.killsubs.bot.plist > ~/Library/LaunchAgents/com.killsubs.bot.plist
    launchctl unload ~/Library/LaunchAgents/com.killsubs.bot.plist 2>/dev/null || true
    launchctl load ~/Library/LaunchAgents/com.killsubs.bot.plist
    echo "Running. Logs: tail -f ${ROOT}/data/killsubs.log"
    ;;
  *) echo "Start manually with: .venv/bin/killsubs run" ;;
esac
