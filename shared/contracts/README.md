# Message contracts

JSON Schemas (draft 2020-12) of the messages between devices and the cloud. They are generated from the models in `cloud/backend/app/contracts.py`, which the cloud's adapter and ingestion API validate with. Do not edit the files by hand: change the models and run

```bash
cd cloud/backend && .venv/bin/python -m app.contracts
```

A unit test (`tests/unit/test_contracts.py`) fails while a file differs from its model.

| File | Topic | Sent by | Decision |
|---|---|---|---|
| `alert-payload-v1.schema.json` | `mm/fixed/{wearable}/alert` | Wearable (forwarded by its gateway) | `docs/decisions/cloud-backend.md` D6 |
| `status-v1.schema.json` | `mm/fixed/{wearable}/status`, `mm/gateway/{gateway}/status` | Gateway: the wearable's presence, and its own | D15 |
| `ids-event-v1.schema.json` | `mm/gateway/{gateway}/ids_event` | Gateway IDS/IPS | D15 |
| `ingest-v1.schema.json` | (HTTP, `POST /internal/ingest`) | The cloud's MQTT adapter, to the ingestion API | D7 |
| `command-v1.schema.json` | `mm/fixed/{wearable}/command` | The cloud; republished by the wearable's gateway | Iteration 5, D-5 |
| `command-ack-v1.schema.json` | `mm/fixed/{wearable}/command_ack` | Wearable | Iteration 5 |
| `telemetry-v1.schema.json` | `mm/fixed/{wearable}/telemetry` | Wearable, during an on-demand recording | Iteration 5, D-6, D-7 |

command-ack-v1 and telemetry-v1 are ingested (ingest-v1 `msg_type` `command_ack` and `telemetry`); command-v1 is only sent, by the cloud's API through EMQX's REST API, and the EMQX rule keeps it out of ingestion.

Rules shared by every payload:
- Unknown fields are refused. A change is a new version, with a new `v` and a new file.
- Times are RFC 3339 with a zone, for example `2026-11-02T10:15:03.120Z`.
- The sending device is never named in the payload. It comes from the topic and, for the gateway, from the broker (D1).
- `sent_at` is for the latency benchmark only and is never used in a security decision.

`samples` in an alert or a telemetry chunk is `n_samples` little-endian signed 16-bit values, Base64 with padding. The schema cannot express this check, but the cloud makes it: the samples must decode to exactly `2 × n_samples` bytes.

On-demand ECG:
- `command-v1` is `ecg_start` (with `duration_s`, 10–300) or `ecg_stop` (with the `recording_id` to stop). Every command has `expires_at`; the wearable refuses it after that time, and also refuses it until its clock is set.
- A start's `command_id` becomes the recording's id: each telemetry-v1 chunk carries it as `recording_id`.
- A wearable answers each command with one `command-ack-v1`, `accepted` or `rejected` with a `reason`. A redelivered command gets the same ack again and starts nothing.
- A chunk's samples start at `recording_start + first_sample / fs_hz`. `seq` goes up by one per chunk, so a gap is a skipped chunk. The last chunk has `final: true` and an `end_reason`.
