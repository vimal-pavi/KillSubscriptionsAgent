#!/usr/bin/env bash
# Install KillSubs on Linux (incl. Raspberry Pi OS) or macOS, as your normal user.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd)"
unset PYTHONPATH PYTHONHOME DYLD_LIBRARY_PATH DYLD_FALLBACK_LIBRARY_PATH

# Pick a Python 3.11+. Avoid Anaconda/conda Pythons: their bundled OpenSSL clashes with
# the `cryptography` wheel ("symbol not found in flat namespace"). Override with PYTHON=/path.
is_ok() {
  [ -x "$1" ] || return 1
  case "$("$1" -c 'import sys; print(sys.prefix)' 2>/dev/null)" in
    *conda*|*miniforge*|*mambaforge*|*anaconda*) return 1 ;;
  esac
  "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null
}
PY="${PYTHON:-}"
if [ -z "$PY" ]; then
  for c in /opt/homebrew/bin/python3.13 /opt/homebrew/bin/python3.12 /opt/homebrew/bin/python3.11 \
           /usr/local/bin/python3.13 /usr/local/bin/python3.12 /usr/local/bin/python3.11 \
           /usr/bin/python3 "$(command -v python3.13 || true)" "$(command -v python3.12 || true)" \
           "$(command -v python3.11 || true)" "$(command -v python3 || true)"; do
    if [ -n "$c" ] && is_ok "$c"; then PY="$c"; break; fi
  done
fi
if [ -z "$PY" ]; then
  echo "Need a non-Anaconda Python 3.11 or newer."
  [ "$(uname -s)" = Darwin ] && echo "Install one with:  brew install python@3.12   then run this script again."
  exit 1
fi
echo "Using Python: $PY ($("$PY" --version))"

"$PY" -m venv --clear .venv
.venv/bin/pip install --upgrade pip >/dev/null
.venv/bin/pip install --prefer-binary -r requirements.txt
.venv/bin/pip install -e . --no-deps
if ! .venv/bin/python -c "import cryptography.fernet, telegram, googleapiclient, anthropic, defusedxml" 2>/tmp/killsubs-import.err; then
  echo; echo "Installed packages fail to load:"; tail -3 /tmp/killsubs-import.err
  echo "Try: conda deactivate (until the prompt no longer shows '(base)'), then rerun with"
  echo "     PYTHON=/opt/homebrew/bin/python3.12 ./deploy/install.sh"
  exit 1
fi
echo "Packages OK."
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
