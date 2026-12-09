"""TC-W01 (host part) and TC-W04: the firmware's alert passes the cloud contract; the checker refuses
what ingestion would. Run with the cloud backend's environment:

    cloud/backend/.venv/bin/python -m pytest firmware/wearable/tools

The host build needs gcc and cJSON's source: the ESP-IDF managed component after `idf.py build`,
or a directory named by MM_CJSON_DIR (CI clones cJSON there). Without them that test is skipped.
"""
import base64
import json
import math
import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parent
WEARABLE = TOOLS.parent
REPO = WEARABLE.parents[1]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(REPO / "cloud" / "backend"))
from check_capture import check  # noqa: E402
from tests.messages import alert_payload, status_payload  # noqa: E402

DEVICE = "8f0f5194-93bf-4e1d-8e72-f96fa1f3df21"


def line(msg_type: str, payload: dict, device: str = DEVICE) -> str:
    return f"mm/fixed/{device}/{msg_type} {json.dumps(payload)}"


def cjson_dir() -> Path | None:
    if os.environ.get("MM_CJSON_DIR"):
        return Path(os.environ["MM_CJSON_DIR"])
    found = sorted((WEARABLE / "managed_components").glob("espressif__cjson/**/cJSON.c"))
    return found[0].parent if found else None


def test_tc_w01_firmware_alert_passes_the_contract(tmp_path):
    source = cjson_dir()
    if not shutil.which("gcc") or not source or not (source / "cJSON.c").exists():
        pytest.skip("needs gcc and cJSON's source (idf.py build, or MM_CJSON_DIR)")
    binary = tmp_path / "alert_host"
    subprocess.run(["gcc", "-Wall", "-Wextra", "-Werror", f"-I{TOOLS / 'host_stubs'}", f"-I{WEARABLE / 'main'}",
                    f"-I{source}", str(TOOLS / "host_stubs" / "main.c"), str(WEARABLE / "main" / "alert.c"),
                    str(source / "cJSON.c"), "-lm", "-o", str(binary)], check=True)
    lines = subprocess.run([str(binary), DEVICE], check=True, capture_output=True, text=True).stdout.splitlines()

    report = check(lines, DEVICE)
    assert report.errors == []
    assert report.counts == {"alert": 3, "status": 0}
    first = json.loads(lines[0].partition(" ")[2])
    assert (first["fs_hz"], first["n_samples"], first["lead"]) == (360, 1080, "SYNTH")
    assert first["screening"] == {"label": "abnormal", "confidence": 1, "model": "button-stub-0"}

    # A model alert: the last 10 s from the ADS1292, which the cloud stores as sent.
    model = json.loads(lines[2].partition(" ")[2])
    assert (model["fs_hz"], model["n_samples"], model["lead"]) == (500, 5000, "II")
    assert model["screening"] == {"label": "V", "confidence": 0.875, "model": "farag-1dcnn-p1best-int8-s0"}
    raw = base64.b64decode(model["samples"])
    assert struct.unpack("<3h", raw[:6]) == tuple(round(30000 * math.sin(i * 0.37)) for i in range(3))
    for payload_line in lines:
        payload_bytes = len(payload_line.partition(" ")[2].encode())
        assert payload_bytes < 16384 - 128, "must fit the firmware's 16 KB MQTT out buffer"


def test_tc_w04_valid_capture_passes():
    report = check([line("status", status_payload()), line("alert", alert_payload(seq=0)),
                    line("alert", alert_payload(seq=1)), line("status", status_payload("offline"))], DEVICE)
    assert report.errors == []
    assert report.counts == {"alert": 2, "status": 2}


def test_tc_w04_reboot_restarts_seq():
    assert check([line("alert", alert_payload(seq=5)), line("alert", alert_payload(seq=0))]).errors == []


@pytest.mark.parametrize("lines, reason", [
    ([line("alert", {"device_id": DEVICE, "type": "test_alert", "message": "Periodic ESP32 test alert",
                     "timestamp": 1761100000})], "alert is not valid"),
    ([line("alert", alert_payload(n_samples=10, samples=alert_payload()["samples"]))], "alert is not valid"),
    ([line("alert", alert_payload(), device="someone-else")], "expected"),
    ([line("result", {})], "unexpected topic"),
    ([line("telemetry", {})], "telemetry is not valid"),
    ([line("status", status_payload(revocation_version=3))], "revocation_version"),
    ([line("alert", alert_payload(seq=1)), line("alert", alert_payload(seq=3))], "seq 3 follows 1"),
    ([line("alert", alert_payload(msg_id="0b9d2c55-3bb5-4c4b-9e57-2a43a5d6a6c1", seq=0)),
      line("alert", alert_payload(msg_id="0b9d2c55-3bb5-4c4b-9e57-2a43a5d6a6c1", seq=1))], "repeats"),
    ([line("alert", alert_payload(segment_start="2026-10-30T12:00:05Z", sent_at="2026-10-30T12:00:00Z"))],
     "later than sent_at"),
    (["mm/fixed/x/alert not-json"], "alert is not valid"),
])
def test_tc_w04_checker_refuses(lines, reason):
    errors = check(lines, DEVICE).errors
    assert errors and reason in errors[-1]


# --- H-W05's checker: commands, acks and telemetry (Iteration 5) -------------------------------

def recording_lines(seqs=(0, 1, 2), final_seq=2, recording=None, n=500):
    from tests.messages import command_ack_payload, ecg_start, telemetry_payload
    start = ecg_start(30, **({"command_id": recording} if recording else {}))
    rid = start["command_id"]
    lines = [line("command", start), line("command_ack", command_ack_payload(rid))]
    for seq in seqs:
        extra = {"final": True, "end_reason": "duration"} if seq == final_seq else {}
        lines.append(line("telemetry", telemetry_payload(rid, seq, n_samples=n, first_sample=seq * n, **extra)))
    return rid, lines


def test_h_w05_a_whole_recording_passes():
    rid, lines = recording_lines()
    report = check(lines[1:], DEVICE)  # gw_services cannot read commands: usually none in a capture
    assert report.errors == [] and report.recordings == {rid: "duration"}
    report = check(lines, DEVICE)
    assert report.errors == [] and report.warnings == []
    assert report.counts == {"alert": 0, "status": 0, "command": 1, "command_ack": 1, "telemetry": 3}
    assert report.recordings == {rid: "duration"}


def test_h_w05_a_skipped_chunk_is_a_warning():
    rid, lines = recording_lines(seqs=(0, 2, 3), final_seq=3)
    report = check(lines, DEVICE)
    assert report.errors == [] and report.warnings == [f"recording {rid}: chunks 1..1 skipped"]


def test_h_w05_a_chunk_after_the_final_one_fails():
    _, lines = recording_lines(seqs=(0, 1, 2), final_seq=1)
    assert any("after the final one" in e for e in check(lines, DEVICE).errors)


def test_h_w05_telemetry_without_an_accepted_start_fails():
    from tests.messages import command_ack_payload
    rid, lines = recording_lines()
    lines[1] = line("command_ack", command_ack_payload(rid, "rejected", reason="busy"))
    assert any("no accepted ack" in e for e in check(lines, DEVICE).errors)


def test_h_w05_a_wrong_first_sample_fails():
    from tests.messages import telemetry_payload
    rid, lines = recording_lines(seqs=(0,), final_seq=None)
    lines.append(line("telemetry", telemetry_payload(rid, 1, first_sample=400)))
    assert any("expected 500" in e for e in check(lines, DEVICE).errors)


def test_h_w05_an_ack_that_changes_fails():
    from tests.messages import command_ack_payload
    rid, lines = recording_lines(seqs=())
    lines.append(line("command_ack", command_ack_payload(rid, "rejected", reason="busy")))
    assert any("acked rejected/busy after accepted/None" in e for e in check(lines, DEVICE).errors)
