"""Checks a wearable's messages against the cloud's own contracts (H-W01, H-W02, H-W05).

Input is a capture in `mosquitto_sub -v` form, one `<topic> <payload>` per line, for example from
the gateway's services listener:

    mosquitto_sub -h 127.0.0.1 -u gw_services -P "$PI_GW_SERVICES_PASS" -v -t 'mm/fixed/+/#' > capture.txt
    cloud/backend/.venv/bin/python firmware/wearable/tools/check_capture.py capture.txt --device-id <uuid>

The payloads are validated with alert-payload-v1 and status-v1 from cloud/backend/app/contracts.py,
so the check is the one ingestion applies. On top of that, per device: seq goes up, no msg_id
repeats, and segment_start is not later than sent_at.

On-demand ECG (Iteration 5): commands (command-v1, as the gateway republishes them), acks
(command-ack-v1) and telemetry (telemetry-v1) are checked too. Per recording: it follows an
accepted ack of its start command (the recording_id is the start's command_id; gw_services cannot
read commands, so a capture usually has none), seq goes up by 1 (a gap is reported as a warning: the wearable
skips a chunk when its outbox is full), first_sample follows the previous chunk, fs_hz does not
change, and nothing comes after the final chunk. Each command gets exactly one ack, repeated only
for a redelivered command. Exits 1 if any line fails.
"""
import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "cloud" / "backend"))
from app.contracts import AlertPayload, Command, CommandAck, StatusPayload, Telemetry  # noqa: E402
from pydantic import ValidationError  # noqa: E402

CONTRACTS = {"alert": AlertPayload, "status": StatusPayload, "command": Command, "command_ack": CommandAck,
             "telemetry": Telemetry}


@dataclass
class Recording:
    last_seq: int
    next_sample: int
    fs_hz: int
    final: bool = False


@dataclass
class Report:
    counts: dict[str, int] = field(default_factory=lambda: {"alert": 0, "status": 0})
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    recordings: dict[str, str] = field(default_factory=dict)  # recording_id -> how it ended, or "open"


def check(lines: list[str], device_id: str | None = None) -> Report:
    report = Report()
    last_seq: dict[str, int] = {}
    seen_ids: set[tuple[str, str]] = set()
    acks: dict[str, str] = {}  # command_id -> the first ack's status/reason
    accepted: set[str] = set()  # command_ids acked as accepted
    recordings: dict[str, Recording] = {}
    for number, line in enumerate(lines, 1):
        line = line.strip()
        if not line:
            continue

        def fail(reason: str) -> None:
            report.errors.append(f"line {number}: {reason}")

        topic, _, raw = line.partition(" ")
        parts = topic.split("/")
        if len(parts) != 4 or parts[:2] != ["mm", "fixed"] or parts[3] not in CONTRACTS:
            fail(f"unexpected topic {topic!r}")
            continue
        sender, msg_type = parts[2], parts[3]
        if device_id and sender != device_id:
            fail(f"topic names {sender}, expected {device_id}")
        try:
            payload = CONTRACTS[msg_type].model_validate(json.loads(raw))
        except (json.JSONDecodeError, ValidationError) as error:
            fail(f"{msg_type} is not valid: {error}".replace("\n", "; "))
            continue
        report.counts[msg_type] = report.counts.get(msg_type, 0) + 1
        if msg_type == "command":  # in a capture only when the subscriber may read commands
            continue
        if msg_type == "command_ack":
            ack = f"{payload.status}/{payload.reason}"
            command_id = str(payload.command_id)
            if command_id in acks and acks[command_id] != ack:
                fail(f"command {command_id} acked {ack} after {acks[command_id]}")
            acks.setdefault(command_id, ack)
            if payload.status == "accepted":
                accepted.add(command_id)
            continue
        if msg_type == "telemetry":
            check_chunk(payload, accepted, recordings, report, fail)
            continue
        if msg_type == "status":
            if payload.revocation_version is not None:
                fail("a wearable's status must not carry revocation_version (D16)")
            continue

        if (sender, str(payload.msg_id)) in seen_ids:
            fail(f"msg_id {payload.msg_id} repeats")
        seen_ids.add((sender, str(payload.msg_id)))
        # seq restarts at 0 when the wearable reboots, so only a step other than +1 is reported.
        previous = last_seq.get(sender)
        if previous is not None and payload.seq not in (previous + 1, 0):
            fail(f"seq {payload.seq} follows {previous}")
        last_seq[sender] = payload.seq
        if payload.sent_at and payload.segment_start > payload.sent_at:
            fail("segment_start is later than sent_at")
    for recording_id, rec in recordings.items():
        report.recordings.setdefault(recording_id, "open")
    return report


def check_chunk(chunk: Telemetry, accepted: set[str], recordings: dict, report: Report, fail) -> None:
    recording_id = str(chunk.recording_id)
    rec = recordings.get(recording_id)
    if rec is None:
        if recording_id not in accepted:
            fail(f"recording {recording_id} has no accepted ack of its ecg_start before it")
        if chunk.seq != 0 or chunk.first_sample != 0:
            report.warnings.append(f"recording {recording_id} starts at seq {chunk.seq} (the capture began late?)")
        rec = recordings[recording_id] = Recording(chunk.seq - 1, chunk.first_sample, chunk.fs_hz)
    if rec.final:
        fail(f"recording {recording_id}: chunk {chunk.seq} after the final one")
        return
    if chunk.fs_hz != rec.fs_hz:
        fail(f"recording {recording_id}: fs_hz changed from {rec.fs_hz} to {chunk.fs_hz}")
    if chunk.seq <= rec.last_seq:
        fail(f"recording {recording_id}: seq {chunk.seq} after {rec.last_seq}")
    elif chunk.seq == rec.last_seq + 1:
        if chunk.first_sample != rec.next_sample:
            fail(f"recording {recording_id}: chunk {chunk.seq} starts at sample {chunk.first_sample}, "
                 f"expected {rec.next_sample}")
    else:
        report.warnings.append(f"recording {recording_id}: chunks {rec.last_seq + 1}..{chunk.seq - 1} skipped")
        if chunk.first_sample < rec.next_sample:
            fail(f"recording {recording_id}: chunk {chunk.seq} starts at sample {chunk.first_sample}, "
                 f"before {rec.next_sample}")
    if chunk.sent_at and chunk.recording_start > chunk.sent_at:
        fail(f"recording {recording_id}: recording_start is later than sent_at")
    rec.last_seq, rec.next_sample = chunk.seq, chunk.first_sample + chunk.n_samples
    if chunk.final:
        rec.final = True
        report.recordings[recording_id] = chunk.end_reason


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("capture", type=Path)
    parser.add_argument("--device-id", help="the wearable's id (its certificate CN)")
    args = parser.parse_args()
    report = check(args.capture.read_text().splitlines(), args.device_id)
    for error in report.errors:
        print(error)
    for warning in report.warnings:
        print(f"warning: {warning}")
    for recording_id, ended in report.recordings.items():
        print(f"recording {recording_id}: {ended}")
    counts = ", ".join(f"{name}: {n}" for name, n in report.counts.items())
    print(f"{counts}, errors: {len(report.errors)}")
    return 1 if report.errors or not any(report.counts.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
