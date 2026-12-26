#!/bin/sh
# CoursePilot server maintenance helper. Runs as root.
#
# Installed once to /usr/local/sbin/usc-alarm-host by the command on the Root
# page, and started by usc-alarm-host.path whenever the app drops a request
# file into its data/host-requests directory. The app runs unprivileged, so
# this is the only way it can affect the server, and only through the fixed
# requests below:
#
#   upgrade            install all available Ubuntu updates
#   upgrade-reboot     the same, then reboot only if Ubuntu asks for it
#   reboot             reboot now
#   autoupdate-on/off  turn automatic security updates on or off
#   autoreboot-on/off  let automatic updates reboot at night when needed
#
# Safety rules: request files are matched by fixed names and never read, the
# requests directory must not be a symlink, and every request is deleted
# before it is acted on (if that fails, nothing happens, so nothing can loop).

set -u

DIR="${1:?usage: usc-alarm-host <requests dir>}"
APT_CONF="${USC_ALARM_APT_CONF_DIR:-/etc/apt/apt.conf.d}"
RUN_DIR="${USC_ALARM_RUN_DIR:-/run}"
LOG="${USC_ALARM_HOST_LOG:-/var/log/usc-alarm-host.log}"
REBOOT_TIME="11:00"   # server time; 3-4 a.m. Pacific when the server is on UTC

say() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*"; }

# Keep the log small; systemd appends to it, so truncating is safe.
if [ -f "$LOG" ] && [ "$(wc -c < "$LOG")" -gt 262144 ]; then
  : > "$LOG"
fi

if [ ! -d "$DIR" ] || [ -L "$DIR" ]; then
  say "== refused: $DIR is not a plain directory"
  exit 1
fi

take() {
  # Succeeds (and removes the request) only if the request was present.
  if [ -e "$DIR/$1" ] || [ -L "$DIR/$1" ]; then
    rm -f -- "$DIR/$1" || exit 1
    return 0
  fi
  return 1
}

if take autoupdate-off; then
  say "== start: autoupdate-off"
  printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "0";\n' \
    > "$APT_CONF/99usc-alarm-updates"
  say "== finished: autoupdate-off ok"
fi

if take autoupdate-on; then
  say "== start: autoupdate-on"
  status=ok
  if ! command -v unattended-upgrade >/dev/null 2>&1; then
    DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y unattended-upgrades \
      || status="failed $?"
  fi
  printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n' \
    > "$APT_CONF/99usc-alarm-updates"
  say "== finished: autoupdate-on $status"
fi

if take autoreboot-off; then
  say "== start: autoreboot-off"
  printf 'Unattended-Upgrade::Automatic-Reboot "false";\n' > "$APT_CONF/99usc-alarm-reboot"
  say "== finished: autoreboot-off ok"
fi

if take autoreboot-on; then
  say "== start: autoreboot-on"
  printf 'Unattended-Upgrade::Automatic-Reboot "true";\nUnattended-Upgrade::Automatic-Reboot-Time "%s";\n' \
    "$REBOOT_TIME" > "$APT_CONF/99usc-alarm-reboot"
  say "== finished: autoreboot-on ok"
fi

reboot_after=0
do_upgrade=0
# One request for "update, then reboot if needed", so the two halves can't
# arrive separately.
if take upgrade-reboot; then
  do_upgrade=1
  reboot_after=needed
fi
if take upgrade; then
  do_upgrade=1
fi

if [ "$do_upgrade" = 1 ]; then
  say "== start: upgrade"
  export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a
  if apt-get -o DPkg::Lock::Timeout=600 update \
    && apt-get -o DPkg::Lock::Timeout=600 -o Dpkg::Options::=--force-confdef \
         -o Dpkg::Options::=--force-confold -y --with-new-pkgs upgrade \
    && apt-get -y autoremove; then
    say "== finished: upgrade ok"
  else
    say "== finished: upgrade failed $?"
    if [ "$reboot_after" = needed ]; then
      reboot_after=0
    fi
  fi
fi

if take reboot; then
  reboot_after=now
fi

if [ "$reboot_after" = needed ] && [ ! -e "$RUN_DIR/reboot-required" ]; then
  say "== note: no reboot needed"
  reboot_after=0
fi

if [ "$reboot_after" != 0 ]; then
  say "== start: reboot"
  systemctl reboot
fi
