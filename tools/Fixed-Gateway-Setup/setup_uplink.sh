#!/usr/bin/env bash
# MedMusketeer - gateway uplink setup on the fixed gateway (Raspberry Pi). Run with sudo, after
# setup_mosquitto.sh and `mmca deploy` (the uplink uses the same gateway certificate).
# Usage: sudo ./setup_uplink.sh CLOUD_HOST [path/to/gateway/uplink]
#   CLOUD_HOST: the cloud's MQTT address, e.g. mqtt.medmusketeer.site (the cloud is verified by name, not address).
# Installs gateway/uplink into /opt/medmusketeer/uplink, writes /etc/medmusketeer/uplink.toml and
# the systemd unit medmusketeer-uplink (runs as mosquitto; see docs/iterations/iteration-4-revocation-sync.md).
# Creates the bridge's own login on the gateway broker, gw_uplink (reads mm/fixed/+/alert, status,
# telemetry and command_ack; writes mm/fixed/+/command); its password is random and kept in
# /etc/medmusketeer/uplink-local.secret. Run it again after an update: it rewrites gw_uplink's ACL block.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run as root (sudo)."; exit 1; }
CLOUD_HOST=${1:?usage: setup_uplink.sh CLOUD_HOST [uplink source dir]}
SOURCE=${2:-"$(cd "$(dirname "$0")/../../gateway/uplink" && pwd)"}
[[ "$CLOUD_HOST" =~ ^[A-Za-z0-9.:-]+$ ]] || { echo "CLOUD_HOST must be a host name or address"; exit 1; }
[ -f "$SOURCE/pyproject.toml" ] || { echo "No uplink source at $SOURCE"; exit 1; }
VENV=/opt/medmusketeer/uplink
CONF=/etc/medmusketeer/uplink.toml
SECRET=/etc/medmusketeer/uplink-local.secret
PASSWD=/etc/mosquitto/passwd
SERVICES_ACL=/etc/mosquitto/acl/services.acl
UNIT=/etc/systemd/system/medmusketeer-uplink.service

echo "[1/7] Checking Mosquitto"
[ -f /var/lib/medmusketeer/wearables.acl ] && [ -f "$PASSWD" ] && [ -f "$SERVICES_ACL" ] \
  || { echo "Run setup_mosquitto.sh first"; exit 1; }
if ! grep -qs '^pid_file /run/mosquitto/mosquitto.pid' /etc/mosquitto/mosquitto.conf; then
  echo "  WARNING: /etc/mosquitto/mosquitto.conf has no 'pid_file /run/mosquitto/mosquitto.pid';"
  echo "  set mosquitto_pid_file or reload_command in $CONF, or the uplink cannot reload the broker."
fi

echo "[2/7] Gateway clock"
# After a reboot without network the clock must not jump back: certificate validity and the
# timestamps of buffered data depend on it (iteration-4-revocation-sync.md, Slice 3). fake-hwclock
# restores the last saved time at boot (Raspberry Pi OS normally has it); a Pi 5 also has an RTC,
# which keeps time only with its battery fitted.
apt-get install -y fake-hwclock
if [ -e /dev/rtc0 ]; then
  echo "  RTC present: fit its battery (Pi 5: the J5 connector), or it resets when power is removed."
fi
timedatectl show -p NTPSynchronized --value | grep -qx yes \
  && echo "  Clock synchronised (NTP)." \
  || echo "  WARNING: clock not synchronised by NTP yet; check: timedatectl"

echo "[3/7] Installing the uplink into $VENV"
apt-get install -y python3-venv
python3 -m venv "$VENV"
"$VENV/bin/pip" install --quiet --upgrade pip
"$VENV/bin/pip" install --quiet "$SOURCE"

echo "[4/7] Writing $CONF"
install -d -m 755 /etc/medmusketeer
if [ ! -f "$CONF" ]; then
  sed "s/CLOUD_HOST/$CLOUD_HOST/" "$SOURCE/deploy/uplink.toml.example" > "$CONF"
else
  echo "  $CONF exists, leaving it alone"
fi
chown root:mosquitto "$CONF"
chmod 640 "$CONF"

echo "[5/7] The bridge's login on the gateway broker (gw_uplink)"
if [ ! -s "$SECRET" ]; then
  (umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > "$SECRET")
  echo "  New password in $SECRET"
fi
chown root:mosquitto "$SECRET"
chmod 640 "$SECRET"
# The password-file line, in mosquitto_passwd's format ($7$: PBKDF2-SHA512, 101 iterations), made
# here so that the password never appears on a command line (mosquitto_passwd -b would put it there).
python3 - "$SECRET" "$PASSWD" <<'EOF'
import base64, hashlib, os, sys
secret, passwd = sys.argv[1], sys.argv[2]
password = open(secret).read().strip()
salt = os.urandom(12)
digest = hashlib.pbkdf2_hmac("sha512", password.encode(), salt, 101)
line = f"gw_uplink:$7$101${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}\n"
lines = [l for l in open(passwd).read().splitlines(keepends=True) if not l.startswith("gw_uplink:")]
with open(passwd, "w") as handle:
    handle.writelines(lines + [line])
EOF
# Keep this block in step with setup_mosquitto.sh, which writes the same lines.
# Rewritten every time, so that a gateway set up before a change gets the new lines: the old
# block (its comment, "user gw_uplink" and its topic lines) is removed and the current one appended.
python3 - "$SERVICES_ACL" <<'EOF'
import sys
path = sys.argv[1]
BLOCK = """# The uplink bridge (gateway/uplink): forwards wearable messages to the cloud and delivers commands
user gw_uplink
topic read  mm/fixed/+/alert
topic read  mm/fixed/+/status
topic read  mm/fixed/+/telemetry
topic read  mm/fixed/+/command_ack
topic write mm/fixed/+/command
"""
kept, inside = [], False
for line in open(path).read().splitlines():
    stripped = line.strip()
    if stripped.startswith("# The uplink bridge"):
        continue
    if stripped == "user gw_uplink":
        inside = True
        continue
    if inside and stripped.startswith(("topic ", "pattern ")):
        continue
    inside = False
    kept.append(line)
while kept and not kept[-1].strip():
    kept.pop()
open(path, "w").write("\n".join(kept) + "\n\n" + BLOCK)
EOF
echo "  gw_uplink's block in $SERVICES_ACL is current"
chown mosquitto: "$PASSWD" "$SERVICES_ACL"
chmod 600 "$PASSWD" "$SERVICES_ACL"
# A reload rereads the password and ACL files without dropping the wearables' connections.
systemctl reload mosquitto

echo "[6/7] Installing the systemd unit"
install -m 644 "$SOURCE/deploy/medmusketeer-uplink.service" "$UNIT"
systemctl daemon-reload

echo "[7/7] Starting the uplink"
systemctl enable medmusketeer-uplink
systemctl restart medmusketeer-uplink
sleep 3
if systemctl is-active --quiet medmusketeer-uplink; then
  echo "Uplink running. Logs: journalctl -u medmusketeer-uplink -f"
else
  echo "Uplink failed to start. Check: journalctl -u medmusketeer-uplink -n 50"
  exit 1
fi
