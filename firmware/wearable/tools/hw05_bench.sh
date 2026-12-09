#!/usr/bin/env bash
# H-W05 on the gateway Pi: sends on-demand ECG commands to one wearable as gw_services and captures
# what comes back, for check_capture.py. Run it on the Pi:
#
#   GW_SERVICES_PASS=... ./hw05_bench.sh <device-id> > capture.txt
#   (or leave GW_SERVICES_PASS unset to be asked)
#
# Then, on a machine with the repository:
#   cloud/backend/.venv/bin/python firmware/wearable/tools/check_capture.py capture.txt --device-id <device-id>
#
# Sequence, about 50 s: a 15 s recording that ends on its duration; the same start again (same ack,
# no second recording); an expired start (rejected: expired); a 60 s start, a second start while it
# runs (rejected: busy), and a stop after 5 s (final chunk: stop_command).
set -euo pipefail

device=${1:?usage: $0 <device-id>}
if [[ -z ${GW_SERVICES_PASS:-} ]]; then
  read -rsp "gw_services password: " GW_SERVICES_PASS
  echo >&2
fi
base="mm/fixed/$device"
auth=(-h 127.0.0.1 -p 1883 -u gw_services -P "$GW_SERVICES_PASS")

iso() { date -u -d "@$1" +%Y-%m-%dT%H:%M:%S.%3NZ; }
uuid() { cat /proc/sys/kernel/random/uuid; }

start() { # <command_id> <duration_s> <expires in s (negative: already expired)>
  local now; now=$(date +%s.%N)
  mosquitto_pub "${auth[@]}" -q 1 -t "$base/command" -m \
    "{\"v\":1,\"command_id\":\"$1\",\"type\":\"ecg_start\",\"duration_s\":$2,\"issued_at\":\"$(iso "$now")\",\"expires_at\":\"$(iso "$(echo "$now + $3" | bc)")\"}"
  echo "sent ecg_start $1 ($2 s, expires in $3 s)" >&2
}

stop() { # <command_id> <recording_id>
  local now; now=$(date +%s.%N)
  mosquitto_pub "${auth[@]}" -q 1 -t "$base/command" -m \
    "{\"v\":1,\"command_id\":\"$1\",\"type\":\"ecg_stop\",\"recording_id\":\"$2\",\"issued_at\":\"$(iso "$now")\",\"expires_at\":\"$(iso "$(echo "$now + 15" | bc)")\"}"
  echo "sent ecg_stop $1 for $2" >&2
}

# The capture: every topic of this wearable, including the commands themselves.
mosquitto_sub "${auth[@]}" -q 1 -v -t "$base/#" -W 70 &
capture=$!
sleep 1

first=$(uuid)
start "$first" 15 15
sleep 18                       # 15 s of chunks, then the final one
start "$first" 15 15           # a redelivery: the same ack, nothing new
sleep 1
start "$(uuid)" 15 -1          # expired
sleep 1
second=$(uuid)
start "$second" 60 15
sleep 2
start "$(uuid)" 60 15          # busy
sleep 3
stop "$(uuid)" "$second"       # final chunk with stop_command
sleep 3

kill "$capture" 2>/dev/null || true
wait "$capture" 2>/dev/null || true
echo "done: recordings $first (duration) and $second (stop_command)" >&2
