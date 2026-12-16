#!/usr/bin/env bash
# Bootstrap an Ubuntu/Debian host to run the Nomicronix paper cycle hourly.
#
# Run as root on a fresh VPS:
#   curl -fsSL https://raw.githubusercontent.com/ffrizzyy/nomicronix/main/deploy/bootstrap.sh -o /tmp/bootstrap.sh
#   bash /tmp/bootstrap.sh
#
# Idempotent: re-running updates the code and the systemd units. It never
# enables the timer, because the ledger must be seeded first. See
# deploy/README.md for the full cutover sequence.

set -euo pipefail

REPO="${NOMICRONIX_REPO:-https://github.com/ffrizzyy/nomicronix.git}"
BRANCH="${NOMICRONIX_BRANCH:-main}"
APP=/opt/nomicronix/app
HOME_DIR=/opt/nomicronix
SERVICE=nomicronix-paper

log() { printf '==> %s\n' "$*"; }
fail() { printf 'error: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || fail "run as root (sudo bash $0)"
command -v apt-get >/dev/null || fail "this script targets Debian/Ubuntu (apt-get)"
command -v systemctl >/dev/null || fail "systemd is required"

log "installing base packages"
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq ca-certificates curl git sudo >/dev/null

if ! command -v uv >/dev/null 2>&1; then
  log "installing uv"
  curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh >/dev/null
fi
UV_BIN="$(command -v uv || true)"
[ -n "$UV_BIN" ] && [ -x "$UV_BIN" ] || fail "uv was not installed"
# The unit below uses this fixed path; make it true even if uv came from elsewhere.
[ "$UV_BIN" = "/usr/local/bin/uv" ] || ln -sf "$UV_BIN" /usr/local/bin/uv

if ! id -u nomicronix >/dev/null 2>&1; then
  log "creating the nomicronix service user"
  useradd --system --create-home --home-dir "$HOME_DIR" --shell /bin/bash nomicronix
fi
install -d -o nomicronix -g nomicronix "$HOME_DIR"

if [ -d "$APP/.git" ]; then
  log "updating $APP"
  sudo -u nomicronix -H git -C "$APP" fetch --depth 1 origin "$BRANCH"
  sudo -u nomicronix -H git -C "$APP" reset --hard "origin/$BRANCH"
else
  log "cloning $REPO into $APP"
  install -d -o nomicronix -g nomicronix "$(dirname "$APP")"
  sudo -u nomicronix -H git clone --depth 1 --branch "$BRANCH" "$REPO" "$APP"
fi

log "installing Python dependencies"
sudo -u nomicronix -H bash -lc "cd '$APP' && '/usr/local/bin/uv' sync --frozen"
install -d -o nomicronix -g nomicronix "$APP/data" "$APP/results"

log "installing systemd units"
install -m 0644 "$APP/deploy/$SERVICE.service" "/etc/systemd/system/$SERVICE.service"
install -m 0644 "$APP/deploy/$SERVICE.timer" "/etc/systemd/system/$SERVICE.timer"
systemctl daemon-reload

cat <<'EOF'

Bootstrap complete. The timer is installed but NOT enabled.

Next:
  1. Copy the ledger from the Windows machine (stop its task first):
       powershell -File deploy/copy-ledger.ps1 -HostName <vps-ip>
     It writes into /opt/nomicronix/app/data/.
  2. Run one cycle and read the journal:
       systemctl start nomicronix-paper.service
       journalctl -u nomicronix-paper -n 80 --no-pager
  3. Only after that cycle looks right:
       systemctl enable --now nomicronix-paper.timer
       systemctl list-timers nomicronix-paper.timer

Paper trading uses public market data only: no API key belongs on this host.
EOF
