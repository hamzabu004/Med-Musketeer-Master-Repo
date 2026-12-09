"""TC-W05 (chunks) and TC-W06 (commands): main/ecg_command.c built on the host with gcc, its acks
and telemetry checked with the cloud's own contracts. Run with the cloud backend's environment:

    cloud/backend/.venv/bin/python -m pytest firmware/wearable/tools

Needs gcc and cJSON's source, as test_check_capture.py does; skipped without them.
"""
import base64
import json
import shutil
import struct
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parent
WEARABLE = TOOLS.parent
REPO = WEARABLE.parents[1]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(REPO / "cloud" / "backend"))
from app.contracts import CommandAck, Telemetry  # noqa: E402
from test_check_capture import cjson_dir  # noqa: E402
from tests.messages import ecg_start, ecg_stop  # noqa: E402

NOW = datetime(2026, 12, 9, 10, 15, 3, 120000, tzinfo=UTC)
NOW_US = int(NOW.timestamp() * 1_000_000)


@pytest.fixture(scope="module")
def device(tmp_path_factory):
    source = cjson_dir()
    if not shutil.which("gcc") or not source or not (source / "cJSON.c").exists():
        pytest.skip("needs gcc and cJSON's source (idf.py build, or MM_CJSON_DIR)")
    binary = tmp_path_factory.mktemp("cmd") / "ecg_command"
    subprocess.run(["gcc", "-Wall", "-Wextra", "-Werror", f"-I{TOOLS / 'host_stubs'}", f"-I{WEARABLE / 'main'}",
                    f"-I{source}", str(TOOLS / "host_stubs" / "ecg_command_main.c"),
                    str(WEARABLE / "main" / "ecg_command.c"), str(source / "cJSON.c"), "-lm", "-o", str(binary)],
                   check=True)
    return binary


class Wearable:
    """One host process: a session that lives across requests."""

    def __init__(self, binary):
        self.proc = subprocess.Popen([str(binary)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.when(NOW_US)

    def ask(self, line: str) -> str:
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()
        return self.proc.stdout.readline().rstrip("\n")

    def when(self, now_us: int, clock: bool = True, ready: bool = True) -> None:
        assert self.ask(f"cond {now_us} {int(clock)} {int(ready)}") == "ok"

    def send(self, command: dict | str) -> tuple[str, dict | None]:
        text = command if isinstance(command, str) else json.dumps(command)
        action, _, ack = self.ask(f"cmd {text}").partition(" ")
        if ack == "NONE":
            return action, None
        return action, CommandAck.model_validate_json(ack).model_dump(mode="json", exclude_none=True)

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(5)


@pytest.fixture
def wearable(device):
    w = Wearable(device)
    yield w
    w.close()


def at_now(overrides: dict) -> dict:
    return {"issued_at": NOW.isoformat(), "expires_at": (NOW + timedelta(seconds=15)).isoformat(), **overrides}


def start(duration_s: int = 60, **overrides) -> dict:
    return ecg_start(duration_s, **at_now(overrides))


def stop(recording_id, **overrides) -> dict:
    return ecg_stop(recording_id, **at_now(overrides))


def test_tc_w06_a_valid_start_and_stop(wearable):
    command = start(30)
    action, ack = wearable.send(command)
    assert action == "start"
    assert ack["status"] == "accepted" and ack["command_id"] == command["command_id"] and "reason" not in ack
    action, ack = wearable.send(stop(command["command_id"]))
    assert action == "stop" and ack["status"] == "accepted"


def test_tc_w06_a_second_start_is_busy(wearable):
    assert wearable.send(start())[0] == "start"
    action, ack = wearable.send(start())
    assert action == "none" and ack == {**ack, "status": "rejected", "reason": "busy"}


def test_tc_w06_a_redelivery_gets_the_same_ack_and_starts_nothing(wearable):
    command = start()
    first = wearable.send(command)[1]
    assert wearable.send(stop(command["command_id"]))[0] == "stop"
    # The same start again, even after its expiry: the ack it got, and no second recording.
    wearable.when(NOW_US + 60_000_000)
    action, again = wearable.send(command)
    assert action == "none" and again["status"] == first["status"] == "accepted"


def test_tc_w06_a_redelivered_rejection_stays_rejected(wearable):
    command = start(5)
    assert wearable.send(command)[1]["reason"] == "invalid"
    assert wearable.send(command)[1]["reason"] == "invalid"


@pytest.mark.parametrize("duration", [9, 301])
def test_tc_w06_an_out_of_range_duration_is_invalid(wearable, duration):
    action, ack = wearable.send(start(duration))
    assert action == "none" and ack["reason"] == "invalid"


def test_tc_w06_an_expired_command_is_refused(wearable):
    command = start(expires_at=(NOW - timedelta(milliseconds=1)).isoformat())
    action, ack = wearable.send(command)
    assert action == "none" and ack["reason"] == "expired"


def test_tc_w06_no_clock_or_no_ecg_is_not_ready(wearable):
    wearable.when(NOW_US, clock=False)
    assert wearable.send(start())[1]["reason"] == "not_ready"
    wearable.when(NOW_US, ready=False)
    assert wearable.send(start())[1]["reason"] == "not_ready"


def test_tc_w06_a_stop_for_another_recording(wearable):
    assert wearable.send(stop(uuid.uuid4()))[1]["reason"] == "unknown_recording"
    assert wearable.send(start())[0] == "start"
    assert wearable.send(stop(uuid.uuid4()))[1]["reason"] == "unknown_recording"


def test_tc_w06_a_recording_that_ended_on_its_own_frees_the_wearable(wearable):
    command = start()
    assert wearable.send(command)[0] == "start"
    assert wearable.ask("end") == "ok"
    assert wearable.send(stop(command["command_id"]))[1]["reason"] == "unknown_recording"
    assert wearable.send(start())[0] == "start"


def test_tc_w06_an_unknown_type_is_unsupported(wearable):
    command = {**start(), "type": "ecg_pause"}
    del command["duration_s"]
    assert wearable.send(command)[1]["reason"] == "unsupported"


MALFORMED = {
    "another version": {**start(), "v": 2},
    "an unknown field": {**start(), "patient": "P-1001"},
    "a fractional duration": {**start(), "duration_s": 30.5},
    "no expiry": {k: v for k, v in start().items() if k != "expires_at"},
    "an expiry without zone": {**start(), "expires_at": "2026-12-09T10:15:18"},
    "a stop with a bad recording_id": {**stop(uuid.uuid4()), "recording_id": "42"},
}


@pytest.mark.parametrize("fault", MALFORMED, ids=list(MALFORMED))
def test_tc_w06_malformed_commands_are_invalid(wearable, fault):
    action, ack = wearable.send(MALFORMED[fault])
    assert action == "none" and ack["reason"] == "invalid"


@pytest.mark.parametrize("text", ["not json", "[]", json.dumps({**start(), "command_id": "42"}),
                                  json.dumps({**start(), "pad": "x" * 600})])
def test_tc_w06_without_a_usable_command_id_or_oversized_nothing_is_sent(wearable, text):
    assert wearable.send(text) == ("none", None)


@pytest.mark.parametrize("text, expected", [
    ("2026-12-09T10:15:03.120Z", NOW),
    ("2026-12-09T15:15:03.12+05:00", NOW),
    ("2026-12-09T10:15:03.120000123Z", NOW),
    ("2026-12-09T10:15:03Z", NOW.replace(microsecond=0)),
    ("1999-12-31T23:59:59.5-01:30", datetime(2000, 1, 1, 1, 29, 59, 500000, tzinfo=UTC)),
])
def test_tc_w06_rfc3339_times(wearable, text, expected):
    assert int(wearable.ask(f"time {text}")) == int(expected.timestamp() * 1_000_000)


@pytest.mark.parametrize("text", ["2026-12-09 10:15:03Z", "2026-13-09T10:15:03Z", "2026-12-09T10:15:03",
                                  "2026-12-09T10:15:03.Z", "2026-12-09T10:15:03+0500"])
def test_tc_w06_malformed_times(wearable, text):
    assert wearable.ask(f"time {text}") == "BAD"


def test_tc_w05_time_formatting_round_trips(wearable):
    assert wearable.ask(f"fmt {NOW_US}") == "2026-12-09T10:15:03.120Z"


def test_tc_w05_a_chunk_passes_telemetry_v1_and_fits_the_buffer(wearable):
    text = wearable.ask("chunk 3 500 0 -")
    chunk = Telemetry.model_validate_json(text)
    assert (chunk.seq, chunk.first_sample, chunk.n_samples, chunk.fs_hz) == (3, 1500, 500, 500)
    assert chunk.leads_off == 50 and not chunk.final and chunk.end_reason is None
    assert struct.unpack("<3h", base64.b64decode(chunk.samples)[:6]) == (-20000, -19963, -19926)
    assert chunk.recording_start == datetime(2025, 12, 9, 10, 15, 3, 120000, tzinfo=UTC)
    assert len(text.encode()) < 4096 - 128, "a 1 s chunk is well inside the MQTT buffer"


def test_tc_w05_the_final_chunk_has_its_reason(wearable):
    chunk = Telemetry.model_validate_json(wearable.ask("chunk 9 137 1 stop_command"))
    assert chunk.final and chunk.end_reason == "stop_command" and chunk.n_samples == 137


@pytest.mark.parametrize("request_", ["chunk 0 0 0 -", "chunk 0 2001 0 -", "chunk 0 500 1 -",
                                      "chunk 0 500 0 duration"])
def test_tc_w05_bad_chunks_are_not_built(wearable, request_):
    assert wearable.ask(request_) == "NULL"
