# H-W05: on-demand ECG commands on the bench (2026-12-09)

- Wearable: ESP32-S3-N16R8 with the ADS1292R, firmware `feat/ecg-on-request` at 65348db (flashed from this branch), device 8f0f5194-93bf-4e1d-8e72-f96fa1f3df21.
- Gateway: the fixed gateway Pi (`f-gateway`), Mosquitto 2.0.21; commands sent and the capture taken on its loopback listener as `gw_services` by `firmware/wearable/tools/hw05_bench.sh`.
- `h-w05-commands.txt`: what the script sent. `h-w05-capture.txt`: everything the wearable published meanwhile (gw_services cannot read commands, so they are not in it). `h-w05-check.txt`: `check_capture.py` on the capture: 0 errors.

| Step | Result |
|---|---|
| ecg_start 15 s | accepted; chunks 0-14, 500 samples each, first_sample contiguous; chunk 14 final, `duration` |
| the same start again | the same `accepted` ack; no second recording |
| an expired start | rejected, `expired` |
| ecg_start 60 s | accepted; chunks 0-4 |
| a second start meanwhile | rejected, `busy` |
| ecg_stop after about 5 s | accepted; chunk 5 final with 59 samples, `stop_command` |

A model alert (seq 43, 5000 samples at 500 Hz) was published during the first recording: alerts keep working while streaming.
