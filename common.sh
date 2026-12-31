# Shared by mchoster-site, mchoster-hoster and mchoster-router. Sets up what a fresh
# machine lacks: Python, Docker (hosters) and, without systemd, screen and cron.
# Uses sudo only when something has to be installed.
# The script that sources this sets NAME, ROOT, SCREEN_NAME and LOG first.

say()  { printf '\033[1;36m[%s]\033[0m %s\n' "$NAME" "$*"; }
warn() { printf '\033[1;33m[%s]\033[0m %s\n' "$NAME" "$*" >&2; }
die()  { printf '\033[1;31m[%s]\033[0m %s\n' "$NAME" "$*" >&2; exit 1; }
ME="$(id -un)"
# Started by a system service there may be no HOME.
[[ -n "${HOME:-}" ]] || { HOME="$(eval "printf %s ~$ME")"; export HOME; }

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
  ! is_service || return 0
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

# Started by a service, a screen would end together with that service.
in_screen() {  # FOLDER PROGRAM
  local apart=()
  if grep -qE '/mchoster-[a-z]+\.service' /proc/self/cgroup 2>/dev/null; then
    apart=(systemd-run --user --scope --quiet --collect)
    (( EUID != 0 )) || apart=(systemd-run --scope --quiet --collect)
  fi
  "${apart[@]}" screen -dmS "$SCREEN_NAME" bash -c 'cd "$1" && exec "$3" "$4" >> "$2" 2>&1' _ "$1" "$LOG" "$PY" "$2"
}

is_running() {
  if is_service && service_active; then return 0; fi
  if was_users && user_sysd is-active --quiet "$SCREEN_NAME.service" 2>/dev/null; then return 0; fi
  in_a_screen
}

in_a_screen() {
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

update() {  # site|hoster
  need_python
  [[ ! -d "$ROOT/.git" ]] || need git git
  "$PY" -B "$ROOT/updater.py" apply "$1"
}

undo_interrupted_update() {  # then goes on with the old version's script
  [[ -f "$ROOT/.update/installing.json" ]] || return 0
  "$PY" -B "$ROOT/updater.py" recover || return 0
  local script="$ROOT/mchoster-$NAME"
  [[ -x "$script" ]] || script="$ROOT/start-$NAME"          # its name before 0.12
  exec "$script" "$1"
}

end_it() {
  end_users_service
  is_running || { ! is_service || service_stop; say "not running"; return 0; }
  if is_service; then service_stop; fi
  in_a_screen || return 0
  screen -S "$SCREEN_NAME" -X quit
  for _ in $(seq 20); do in_a_screen || break; sleep 0.25; done
}

launch() {  # FOLDER PROGRAM
  if is_service; then sysd start "$SCREEN_NAME.service" || die "systemd could not start it. Try: $(sysd_shown) status $SCREEN_NAME"
  else in_screen "$1" "$2"; fi
}

how_it_runs() {
  if ! is_running; then warn "not running"
  elif in_a_screen; then say "running in screen '$SCREEN_NAME'"
  else say "running as a service ($(sysd_shown) status $SCREEN_NAME)"; fi
}

# ------------------------------------------------------------- as a service
# With systemd, each program is a service of this user: started with the machine,
# and again if it crashes, without administrator rights. Elsewhere it's screen and cron.
# For root it is an ordinary service of the machine.

USER_UNITS="$HOME/.config/systemd/user" SYSTEM_UNITS=/etc/systemd/system

folder_in() { sed -n 's/^# mchoster in //p' "$1" 2>/dev/null || true; }
# Someone's own service of the same name is left alone; ours is one of root as a user then.
for_machine() {  # [NAME]
  local file="$SYSTEM_UNITS/${1:-$SCREEN_NAME}.service"
  (( EUID == 0 )) && [[ ! -e "$file" || -n "$(folder_in "$file")" ]]
}
unit_file() { if for_machine "${1:-}"; then echo "$SYSTEM_UNITS/${1:-$SCREEN_NAME}.service"; else echo "$USER_UNITS/${1:-$SCREEN_NAME}.service"; fi; }

user_sysd() {  # also from cron or a bare shell
  XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}" systemctl --user "$@"
}
sysd() {  # systemctl, where the service in the last argument is (or this script's)
  local name="${*: -1}"; [[ "$name" == *.service ]] || name="$SCREEN_NAME"
  if for_machine "${name%.service}"; then systemctl "$@"; else user_sysd "$@"; fi
}
sysd_shown() {  # what to type for that
  if for_machine; then echo systemctl
  elif [[ -n "${XDG_RUNTIME_DIR:-}" ]]; then echo "systemctl --user"
  else echo "XDG_RUNTIME_DIR=/run/user/$(id -u) systemctl --user"; fi
}

unit_folder() { folder_in "$(unit_file "${1:-}")"; }
is_service() { [[ "$(unit_folder "${1:-}")" == "$ROOT" ]]; }
service_active() { sysd is-active --quiet "$SCREEN_NAME.service" 2>/dev/null; }
service_stop() { sysd stop "$SCREEN_NAME.service"; }

# Whether this user can have services that run without them being logged in.
can_service() {
  [[ -d /run/systemd/system ]] || return 1
  if for_machine; then return 0; fi
  command -v loginctl >/dev/null || return 1
  if [[ ! -e "/var/lib/systemd/linger/$ME" ]]; then
    loginctl --no-ask-password enable-linger "$ME" 2>/dev/null || as_root loginctl enable-linger "$ME" 2>/dev/null || return 1
  fi
  for _ in $(seq 20); do sysd show-environment >/dev/null 2>&1 && return 0; sleep 0.25; done
  return 1
}

quoted() { printf '%s' "$1" | sed 's/[\\"]/\\&/g; s/%/%%/g'; }        # for a unit file

service_write() {
  local other script path; other="$(unit_folder)"
  if [[ -n "$other" && "$other" != "$ROOT" && -x "$other/mchoster-$NAME" ]]; then
    warn "the mchoster in $other already is this user's $SCREEN_NAME service"; return 1
  fi
  script="$(quoted "$ROOT/mchoster-$NAME" | sed 's/\$/$$/g')"
  path="$(quoted "$(tr : '\n' <<<"$PATH:/usr/local/bin:/usr/bin:/bin:/snap/bin" | awk 'NF && !seen[$0]++' | paste -sd:)")"
  local file whose=" --user" after="" target=default.target; file="$(unit_file)"
  if for_machine; then
    whose="" target=multi-user.target after=$'Wants=network-online.target\nAfter=network-online.target docker.service\n'
  fi
  mkdir -p "$(dirname "$file")"
  # An update that is undone can bring back a version from before services (0.28).
  # Its script has no "run", so that one is started in its own way.
  cat > "$file" <<UNIT
# mchoster in $ROOT
# Written by mchoster-$NAME. To run it in screen instead: ./mchoster-$NAME service off
[Unit]
Description=mchoster $NAME
StartLimitIntervalSec=0
$after
[Service]
Type=exec
Environment="PATH=$path"
ExecStart=/bin/sh -c 'grep -q "^  run)" "\$\$0" && exec "\$\$0" run; exec systemd-run$whose --scope --quiet "\$\$0" boot' "$script"
Restart=on-failure
RestartSec=5
KillMode=$([[ $NAME == router ]] && echo mixed || echo control-group)
TimeoutStopSec=20
SuccessExitStatus=143

[Install]
WantedBy=$target
UNIT
  sysd daemon-reload && sysd enable --quiet "$SCREEN_NAME.service"
}

service_remove() {
  sysd disable --quiet --now "$SCREEN_NAME.service" || true
  rm -f "$(unit_file)"
  sysd daemon-reload || true
}

# Before a start: make this a service if it can be one, also after an update from
# a version that used screen. Whether it starts with the machine stays the same.
KEEP_SCREEN="$ROOT/logs/keep-screen-$NAME"      # someone chose screen, or only that works
MOVED="${MCHOSTER_MOVED:-}"                     # what cron did before: on or off
service_move() {  # on|off|unavailable  whether it starts with the machine
  [[ -e "$KEEP_SCREEN" ]] || end_users_service
  [[ -z "$WAS_USERS" ]] || set -- "$WAS_USERS"
  ! is_service && [[ ! -e "$KEEP_SCREEN" ]] && can_service || return 0
  service_write || return 0
  MOVED=off; [[ "$1" != on ]] || MOVED=on
  export MCHOSTER_MOVED="$MOVED"
  autostart "$MOVED" "$SCREEN_NAME" || true
  [[ $NAME == router ]] || cron_line off "mchoster-$NAME"
}

# In 0.29.0 and 0.29.1, root had it as a service of a user as well.
WAS_USERS=""
was_users() { for_machine && [[ "$(folder_in "$USER_UNITS/$SCREEN_NAME.service")" == "$ROOT" ]]; }
end_users_service() {
  was_users || return 0
  WAS_USERS=off; if user_sysd is-enabled --quiet "$SCREEN_NAME.service" 2>/dev/null; then WAS_USERS=on; fi
  user_sysd disable --quiet --now "$SCREEN_NAME.service" || true
  rm -f "$USER_UNITS/$SCREEN_NAME.service"
  user_sysd daemon-reload || true
}

# It didn't start. If it only just became a service, see if screen still works.
service_failed() {  # START...
  is_service || return 1
  service_stop || true
  [[ -n "$MOVED" ]] || return 1
  local boot="$MOVED"; MOVED=""; unset MCHOSTER_MOVED
  warn "it does not start as a service, trying screen"
  service_remove
  if [[ $NAME != router && $boot == on ]]; then cron_line on "mchoster-$NAME"; fi
  touch "$KEEP_SCREEN"
  ( "$@" ) || { rm -f "$KEEP_SCREEN"; return 1; }
}

service() {  # on|off|status START...
  local wish="$1" was=no boot; shift
  case "$wish" in
    status) is_service && echo on || echo off ;;
    on)
      can_service || die "this needs systemd, and permission to keep services running: sudo loginctl enable-linger $ME"
      if is_running; then was=yes; fi
      end_users_service
      service_write || die "the service could not be set up"
      rm -f "$KEEP_SCREEN"
      cron_line off "mchoster-$NAME"
      if in_a_screen; then end_it; fi
      say "this is a service now, and starts with the machine"
      if [[ $was == yes ]]; then "$@"; else say "start it with ./mchoster-$NAME"; fi ;;
    off)
      touch "$KEEP_SCREEN"
      is_service || { say "this is not a service"; return 0; }
      need screen screen
      if service_active; then was=yes; fi
      boot="$(autostart status "$SCREEN_NAME")"
      service_remove
      if [[ $NAME != router && $boot == on ]]; then need_basics; cron_line on "mchoster-$NAME"; fi
      say "this is not a service any more, and runs in screen"
      if [[ $was == yes ]]; then "$@"; fi ;;
    *) die "usage: ./mchoster-$NAME service on|off|status" ;;
  esac
}

# ------------------------------------------------- starting with the machine
# The service, or else a line in this user's crontab; neither needs administrator
# rights. The site switches it, for itself and (through the hosters) for them.

autostart() {  # on|off|status SCRIPT
  is_service "$2" || { cron_line "$@"; return; }
  case "$1" in
    status) sysd is-enabled --quiet "$2.service" 2>/dev/null && echo on || echo off ;;
    on)  can_service && sysd enable --quiet "$2.service" ;;
    off) sysd disable --quiet "$2.service" ;;
    *)   die "usage: ./$2 autostart on|off|status" ;;
  esac
}

cron_line() {  # on|off|status SCRIPT
  local script="$ROOT/$2" now rest
  command -v crontab >/dev/null || { [[ "$1" != off ]] || return 0; [[ "$1" == status ]] && { echo unavailable; return 0; }; die "cron is not installed. Run ./$2 restart on this machine once."; }
  now="$(crontab -l 2>/dev/null || true)"
  # The other patterns are how earlier versions wrote it.
  rest="$(grep -vF -e "'$script' boot # mchoster" -e "'$ROOT/${2/mchoster/start}' boot # mchoster" <<<"$now" | { [[ "$2" == mchoster-site ]] && grep -vF -e "cd '$ROOT' && ./start-site" || cat; } || true)"
  case "$1" in
    status) [[ "$rest" == "$now" ]] && echo off || echo on ;;
    on)  { [[ -z "$rest" ]] || printf '%s\n' "$rest"; echo "@reboot '$script' boot # mchoster"; } | crontab - ;;
    off) { [[ -z "$rest" ]] || printf '%s\n' "$rest"; } | crontab - ;;
    *)   die "usage: ./$2 autostart on|off|status" ;;
  esac
}
