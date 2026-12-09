# ECG on request: contracts, firmware, gateway, cloud and dashboard

- **Date:** 2026-12-09
- **Type:** code
- **Module:** M2 firmware | M5 gateway | M7 cloud | M8 dashboard
- **Commits:** 388cae5, 65348db, 6529e87, 3dc9e05, db1a859, ef41d53, 9fbf0fb, dac48b8, db48e1c

## What changed
Iteration 5's on-demand live ECG, slices 1 and 3 to 6 (`docs/iterations/iteration-5-ecg-on-demand.md`):
- **Contracts** (`shared/contracts/`): `command-v1` (`ecg_start` with `duration_s` 10-300, or `ecg_stop`; every command has `expires_at`), `command-ack-v1`, `telemetry-v1` (1 s chunks, int16le-base64, with `counts_per_mv`, `sensor` and a leads-off count). ingest-v1 accepts `telemetry` and `command_ack`.
- **Firmware** (`ecg_command.c`, `ecg_stream.c`): the wearable subscribes to its command topic, acks each command once (a repeat gets the same ack and does nothing; invalid, unsupported, not_ready, expired, busy and unknown_recording are refused) and streams 500 samples a second from the sampler's ring until the duration, a stop or a sensor error. The OLED shows `REC 23/60S`.
- **Gateway** (`gateway/uplink`): the uplink bridge (merged from `feat/uplink-bridge`, which the Pi already ran) also forwards telemetry and acks, and delivers commands to online wearables, subscribing on EMQX per online wearable (D-11) and unsubscribing when one goes offline or is revoked. `gw_uplink` may read telemetry and command_ack and write command; `setup_uplink.sh` rewrites its ACL block, so running it again upgrades a gateway.
- **Cloud**: migration 0006; `POST /patients/{id}/recordings`, `POST /recordings/{id}/stop`, `GET /patients/{id}/recordings`, `GET /recordings/{id}?after_seq=N` (D-10: the patient's doctor starts and stops, the doctor and the patient watch); ingestion of acks and chunks into one recording segment; a sweeper for unanswered commands and silent or overrunning streams; the EMQX rule no longer ingests the cloud's own commands.
- **Dashboard**: a Live ECG panel on the doctor's patient page (start, live strip, stop with confirmation, recent recordings) and a live, read-only view on the patient's ECG page. `ecgRequests` is on.

## Why
A doctor could not see a patient's ECG except when the wearable raised an alert. With the ADS1292R streaming at 500 SPS the wearable can send live ECG; this builds the path for it end to end.

## Deviations from the plan
- The wearable checks a repeated `command_id` before anything else, so a QoS 1 redelivery after expiry still gets its first ack, not `expired`.
- `command-ack-v1` gains the reason `unknown_recording` (a stop for another recording), and a rejected ack must carry a reason.
- The live strip shows skipped chunks as a count, not as breaks, and no leads-off shading: the API's chunks do not carry the leads-off count yet.
- TC-C41 publishes the command with the API's own `EmqxApi.publish` inside the api container, rather than through a doctor's request: a doctor token in the stack test needs a ZITADEL project grant.

## Evidence
- Firmware host: `pytest firmware/wearable/tools`: 86 passed, 2 skipped (MIT-BIH data absent); TC-W05, TC-W06.
- H-W05 on the Pi: `docs/testing/evidence/2026-12-09/hardware/` (check_capture: 0 errors).
- Gateway: 54 unit tests; TC-B05 to TC-B16 on Mosquitto 2.0.21 containers: 12 passed.
- Cloud: 490 unit and database tests, then the full-stack ingestion module (7, with TC-C41) on podman: all passed. TC-C36 to TC-C41.
- Dashboard: typecheck, lint, 118 unit tests (TC-D15), 56 sample-mode browser tests on desktop and phone (TC-D16). The API-mode browser test (TC-D17) was updated but not run.
