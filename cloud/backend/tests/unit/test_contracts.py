"""TC-C23 (payload half) at the contracts: what the adapter and the API refuse before touching the
database, and the shared schema files staying in step with the models."""
import json
import uuid

import pytest
from pydantic import ValidationError

from app import contracts
from app.contracts import (AlertPayload, Command, CommandAck, EcgStart, EcgStop, IdsEventPayload, Ingest, StatusPayload,
                           Telemetry)
from tests.messages import (alert_payload, command_ack_payload, ecg_start, ecg_stop, encode, ids_payload, ingest,
                            status_payload, telemetry_payload)


def test_the_shared_schema_files_match_the_models():
    for name, schema in contracts.schemas().items():
        path = contracts.schema_dir() / f"{name}.schema.json"
        assert path.read_text() == contracts.render(schema), f"{path} is stale: run python -m app.contracts"


def test_ingest_v1_refers_to_each_payload_schema():
    payload = contracts.schemas()["ingest-v1"]["properties"]["payload"]
    assert [ref["$ref"] for ref in payload["anyOf"]] == [
        "alert-payload-v1.schema.json", "status-v1.schema.json", "ids-event-v1.schema.json",
        "telemetry-v1.schema.json", "command-ack-v1.schema.json"]


def test_valid_payloads_parse():
    alert = AlertPayload.model_validate(alert_payload(n_samples=4))
    assert len(alert.decoded()) == 8
    assert StatusPayload.model_validate(status_payload("offline", reason="mode_switch")).reason == "mode_switch"
    assert IdsEventPayload.model_validate(ids_payload(mode="ids", action=None, action_result=None)).mode == "ids"


ALERT_FAULTS = {
    "samples shorter than n_samples": {"n_samples": 5, "samples": encode([1, 2, 3, 4])},
    "samples not Base64": {"n_samples": 2, "samples": "!!!!"},
    "another version": {"v": 2},
    "an unknown field": {"patient": "P-1001"},
    "no screening": {"screening": None},
    "confidence above 1": {"screening": {"label": "abnormal", "confidence": 1.5, "model": "m"}},
    "zero sampling rate": {"fs_hz": 0},
    "a time without zone": {"segment_start": "2026-11-02T10:15:03"},
    "msg_id not a UUID": {"msg_id": "42"},
    "negative seq": {"seq": -1},
    "another encoding": {"encoding": "int16be-base64"},
}


@pytest.mark.parametrize("fault", ALERT_FAULTS, ids=list(ALERT_FAULTS))
def test_tc_c23_malformed_alert_payloads_are_refused(fault):
    with pytest.raises(ValidationError):
        AlertPayload.model_validate({**alert_payload(n_samples=4), **ALERT_FAULTS[fault]})


def test_ids_mode_does_not_act():
    with pytest.raises(ValidationError, match="IPS mode"):
        IdsEventPayload.model_validate(ids_payload(mode="ids"))


def test_status_has_two_states():
    with pytest.raises(ValidationError):
        StatusPayload.model_validate(status_payload("asleep"))


def test_ingest_checks_the_payload_against_its_message_type():
    wearable, gateway = uuid.uuid4(), uuid.uuid4()
    message = Ingest.model_validate(ingest(wearable, gateway, "alert", alert_payload(n_samples=4)))
    assert isinstance(message.message, AlertPayload)
    with pytest.raises(ValidationError, match="payload: samples"):
        Ingest.model_validate(ingest(wearable, gateway, "alert", alert_payload(n_samples=4, samples=encode([1]))))
    with pytest.raises(ValidationError, match="a wearable does not send ids_event"):
        Ingest.model_validate(ingest(wearable, gateway, "ids_event", ids_payload()))
    with pytest.raises(ValidationError, match="a fixed_gateway does not send alert"):
        Ingest.model_validate(ingest(gateway, gateway, "alert", alert_payload(n_samples=4), device_type="fixed_gateway"))


def test_describe_names_each_field():
    with pytest.raises(ValidationError) as caught:
        AlertPayload.model_validate(alert_payload(fs_hz=0, lead=""))
    described = contracts.describe(caught.value)
    assert "fs_hz:" in described and "lead:" in described


def test_the_d6_example_is_a_valid_alert_payload():
    example = {"v": 1, "msg_id": "6f1c2e0a-0000-4000-8000-000000000001", "seq": 1842, "type": "alert", "fs_hz": 360,
               "lead": "MLII", "n_samples": 3, "encoding": "int16le-base64", "samples": encode([1, 2, 3]),
               "screening": {"label": "abnormal", "confidence": 0.93, "model": "tinydl-0.1"},
               "segment_start": "2026-11-02T10:15:03.120Z", "sent_at": "2026-11-02T10:15:06.500Z"}
    assert AlertPayload.model_validate_json(json.dumps(example)).seq == 1842


def test_revocation_list_v1():
    from app.contracts import RevocationList
    device, fingerprint = str(uuid.uuid4()), "AB" * 32
    listing = RevocationList.model_validate({
        "v": 1, "version": 3, "issued_at": "2026-11-03T10:15:00Z",
        "devices": [{"device_id": device, "status": "revoked", "since": "2026-11-03T10:14:00Z"}],
        "certificates": [{"device_id": device, "fingerprint": fingerprint, "not_after": None}]})
    assert listing.certificates[0].fingerprint == fingerprint
    for fault in ({"version": 0}, {"devices": [{"device_id": device, "status": "active", "since": "2026-11-03T10:14:00Z"}]},
                  {"certificates": [{"device_id": device, "fingerprint": "ab" * 32, "not_after": None}]},
                  {"issued_at": "2026-11-03T10:15:00"}, {"extra": 1}):
        with pytest.raises(ValidationError):
            RevocationList.model_validate({"v": 1, "version": 1, "issued_at": "2026-11-03T10:15:00Z",
                                           "devices": [], "certificates": [], **fault})


def test_a_gateway_status_may_carry_its_revocation_version():
    assert StatusPayload.model_validate(status_payload("online", revocation_version=7)).revocation_version == 7
    with pytest.raises(ValidationError):
        StatusPayload.model_validate(status_payload("online", revocation_version=-1))


# --- TC-C36: the on-demand ECG contracts (Iteration 5) -----------------------------------------

def test_tc_c36_the_three_on_demand_schemas_are_generated():
    for name in ("command-v1", "command-ack-v1", "telemetry-v1"):
        assert contracts.schemas()[name]["title"] == name


def test_tc_c36_a_command_is_a_start_or_a_stop():
    start = Command.model_validate(ecg_start(30)).root
    assert isinstance(start, EcgStart) and start.duration_s == 30
    stop = Command.model_validate(ecg_stop(start.command_id)).root
    assert isinstance(stop, EcgStop) and stop.recording_id == start.command_id


COMMAND_FAULTS = {
    "too short": ecg_start(9),
    "too long": ecg_start(301),
    "an unknown type": {**ecg_start(), "type": "ecg_pause"},
    "a stop without recording_id": {k: v for k, v in ecg_stop(uuid.uuid4()).items() if k != "recording_id"},
    "a start with recording_id": {**ecg_start(), "recording_id": str(uuid.uuid4())},
    "no expiry": {k: v for k, v in ecg_start().items() if k != "expires_at"},
    "another version": {**ecg_start(), "v": 2},
}


@pytest.mark.parametrize("fault", COMMAND_FAULTS, ids=list(COMMAND_FAULTS))
def test_tc_c36_malformed_commands_are_refused(fault):
    with pytest.raises(ValidationError):
        Command.model_validate(COMMAND_FAULTS[fault])


def test_tc_c36_an_ack_has_a_reason_exactly_when_rejected():
    command = uuid.uuid4()
    assert CommandAck.model_validate(command_ack_payload(command)).reason is None
    assert CommandAck.model_validate(command_ack_payload(command, "rejected", reason="busy")).reason == "busy"
    for bad in (command_ack_payload(command, "rejected"), command_ack_payload(command, reason="busy"),
                command_ack_payload(command, "rejected", reason="tired")):
        with pytest.raises(ValidationError):
            CommandAck.model_validate(bad)


def test_tc_c36_valid_telemetry_parses():
    recording = uuid.uuid4()
    chunk = Telemetry.model_validate(telemetry_payload(recording, seq=3))
    assert chunk.first_sample == 1500 and len(chunk.decoded()) == 1000
    last = Telemetry.model_validate(telemetry_payload(recording, seq=4, final=True, end_reason="duration"))
    assert last.end_reason == "duration"


TELEMETRY_FAULTS = {
    "a wrong sample count": {"n_samples": 499},
    "end_reason without final": {"end_reason": "duration"},
    "final without end_reason": {"final": True},
    "more leads off than samples": {"leads_off": 501},
    "an unknown field": {"patient": "P-1001"},
    "an unknown end_reason": {"final": True, "end_reason": "bored"},
    "a chunk over 2000 samples": {"n_samples": 2001, "samples": encode([0] * 2001)},
    "zero counts per mV": {"counts_per_mv": 0},
}


@pytest.mark.parametrize("fault", TELEMETRY_FAULTS, ids=list(TELEMETRY_FAULTS))
def test_tc_c36_malformed_telemetry_is_refused(fault):
    with pytest.raises(ValidationError):
        Telemetry.model_validate({**telemetry_payload(uuid.uuid4()), **TELEMETRY_FAULTS[fault]})


def test_tc_c36_a_wearable_sends_telemetry_and_acks_through_ingest():
    wearable, gateway, recording = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    chunk = Ingest.model_validate(ingest(wearable, gateway, "telemetry", telemetry_payload(recording)))
    assert isinstance(chunk.message, Telemetry)
    ack = Ingest.model_validate(ingest(wearable, gateway, "command_ack", command_ack_payload(recording)))
    assert isinstance(ack.message, CommandAck)
    with pytest.raises(ValidationError, match="a fixed_gateway does not send telemetry"):
        Ingest.model_validate(ingest(gateway, gateway, "telemetry", telemetry_payload(recording),
                                     device_type="fixed_gateway"))
