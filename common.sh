# Shared by start-site, start-hoster and start-router. Sets up what a fresh
# machine lacks: Python, screen, cron and (hosters) Docker. Uses sudo only when
# something has to be installed.
# The script that sources this sets NAME, ROOT, SCREEN_NAME and LOG first.

say()  { printf '\033[1;36m[%s]\033[0m %s\n' "$NAME" "$*"; }
warn() { printf '\033[1;33m[%s]\033[0m %s\n' "$NAME" "$*" >&2; }
die()  { printf '\033[1;31m[%s]\033[0m %s\n' "$NAME" "$*" >&2; exit 1; }
ME="$(id -un)"

# ------------------------------------------------------------ installing

as_root() {
  if (( EUID == 0 )); then "$@"; return; fi
  command -v sudo >/dev/null || die "this needs administrator rights and there is no sudo. As root, run: $*"
  # Started by the site or at boot there is nobody to type a password.
  if [[ -t 0 ]]; then sudo "$@"; else sudo -n "$@"; fi
}

# packages NAME...  installs all of them, or fails
APT_READY=""
packages() {
  if command -v apt-get >/dev/null; then
    [[ -n "$APT_READY" ]] || { as_root apt-get update -qq || true; APT_READY=yes; }
    as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$@" >/dev/null
  elif command -v dnf    >/dev/null; then as_root dnf install -y -q "$@"
  elif command -v pacman >/dev/null; then as_root pacman -Sy --noconfirm --needed "$@"
  elif command -v zypper >/dev/null; then as_root zypper --non-interactive --quiet install "$@"
  elif command -v apk    >/dev/null; then as_root apk add --quiet "$@"
  else die "can't install software on this kind of Linux. Please install: $*"
  fi
}

# need COMMAND PACKAGE...  installs the first package that provides the command
need() {
  local cmd="$1" p; shift
  command -v "$cmd" >/dev/null && return 0
  say "installing $1 ..."
  for p in "$@"; do packages "$p" 2>/dev/null && command -v "$cmd" >/dev/null && return 0; done
  packages "$1" || true          # once more, with its messages
  command -v "$cmd" >/dev/null || die "could not install $1"
}

service_on() {  # now and after every reboot
  if [[ -d /run/systemd/system ]]; then as_root systemctl enable --now --quiet "$1" || true
  elif command -v rc-update >/dev/null; then as_root rc-update add "$1" default >/dev/null || true; as_root rc-service "$1" start || true
  else as_root service "$1" start >/dev/null 2>&1 || true
  fi
}

# PY: a Python that is new enough
PY=""
find_python() {
  local p
  for p in python3 python3.14 python3.13 python3.12 python3.11; do
    if command -v "$p" >/dev/null && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
      PY="$(command -v "$p")"; return 0
    fi
  done
  return 1
}
need_python() {
  find_python && return 0
  say "installing Python ..."
  local p
  for p in python3 python python3.13 python3.12 python3.11; do packages "$p" 2>/dev/null || true; find_python && return 0; done
  die "could not install Python 3.11 or newer"
}

need_basics() {
  need_python
  need screen screen
  use_screen
  if ! command -v crontab >/dev/null; then
    need crontab cron cronie
    service_on "$( { [[ -e /etc/init.d/cron || -e /lib/systemd/system/cron.service ]] && echo cron; } || { command -v rc-update >/dev/null && echo cronie; } || echo crond)"
  fi
}

# --------------------------------------------------------------- running

# Where screen can't use its shared folder, give it one of our own.
use_screen() {
  [[ -z "${SCREENDIR:-}" ]] && command -v screen >/dev/null || return 0
  local said; said="$(screen -ls 2>&1 || true)"
  if grep -qiE "must have mode|cannot (make|access|create)|permission denied" <<<"$said"; then
    export SCREENDIR="$HOME/.screen"
    mkdir -p -m 700 "$SCREENDIR"
  fi
}
use_screen

is_running() {
  local list; list="$(screen -ls 2>/dev/null || true)"
  grep -qE "\.${SCREEN_NAME}[[:space:]]" <<<"$list"
}

answers() {  # PORT PATH
  "$PY" -c 'import sys,urllib.request; urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}{sys.argv[2]}", timeout=3)' "$1" "$2" 2>/dev/null
}

port_busy() {
  "$PY" -c 'import socket,sys; s=socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(("0.0.0.0", int(sys.argv[1])))' "$1" 2>/dev/null && return 1 || return 0
}

free_port() {  # the first free one from $1 on
  local p="$1"
  while port_busy "$p"; do p=$((p + 1)); done
  echo "$p"
}

setting() {  # KEY DEFAULT, from $CONFIG
  "$PY" -c 'import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2], sys.argv[3]))' "$CONFIG" "$1" "$2"
}

address() {  # this machine, as others on the network see it
  "$PY" -c 'import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
try:
    s.connect(("192.0.2.1", 9)); print(s.getsockname()[0])
except OSError:
    print("127.0.0.1")'
}

update() {  # SCRIPT
  if [[ -d "$ROOT/.git" ]]; then
    need git git
    git -C "$ROOT" pull --ff-only || die "git could not update this folder"
  else
    need curl curl
    local tmp; tmp="$(mktemp)"
    say "downloading the newest version ..."
    curl -fsSL -o "$tmp" "${MCHOSTER_URL:-https://github.com/tyraepaul-source/mchoster/releases/latest/download/mchoster.tar.gz}" \
      && tar -xzf "$tmp" -C "$ROOT" --strip-components=1 || { rm -f "$tmp"; die "the update could not be downloaded"; }
    rm -f "$tmp"
  fi
  exec "$ROOT/$1" restart
}

end_screen() {
  is_running || { say "not running"; return 0; }
  screen -S "$SCREEN_NAME" -X quit
  for _ in $(seq 20); do is_running || break; sleep 0.25; done
}

# ------------------------------------------------- starting with the machine
# A line in this user's crontab, so it needs no administrator rights. The site
# switches it, for itself and (through the hosters) for them.

autostart() {  # on|off|status SCRIPT
  local script="$ROOT/$2" now rest
  command -v crontab >/dev/null || { [[ "$1" == status ]] && { echo unavailable; return 0; }; die "cron is not installed. Run ./$2 restart on this machine once."; }
  now="$(crontab -l 2>/dev/null || true)"
  # The second pattern is how earlier versions wrote it.
  rest="$(grep -vF -e "'$script' boot # mchoster" <<<"$now" | { [[ "$2" == start-site ]] && grep -vF -e "cd '$ROOT' && ./start-site" || cat; } || true)"
  case "$1" in
    status) [[ "$rest" == "$now" ]] && echo off || echo on ;;
    on)  { [[ -z "$rest" ]] || printf '%s\n' "$rest"; echo "@reboot '$script' boot # mchoster"; } | crontab - ;;
    off) { [[ -z "$rest" ]] || printf '%s\n' "$rest"; } | crontab - ;;
    *)   die "usage: ./$2 autostart on|off|status" ;;
  esac
}
