"""Message contracts (D6, D7, D15): what gateways publish and what the ingestion API accepts.

The models here are the source of shared/contracts/*.schema.json, which the firmware and gateway
work read; `python -m app.contracts` rewrites the files and a unit test fails if they differ.
Unknown fields are refused: a change to a payload is a new version (`v`).

- alert-payload-v1: a wearable's alert with its ECG segment and TinyDL screening (D6).
- status-v1: presence, of a wearable (forwarded by its gateway) or of the gateway itself.
- ids-event-v1: one detection of the gateway's IDS/IPS.
- ingest-v1: the normalised message the adapter builds around one of them (D7).
- revocation-list-v1: the other direction, what the cloud publishes to every gateway (D16).
- command-v1, command-ack-v1, telemetry-v1: on-demand ECG (Iteration 5). The cloud sends a
  command to one wearable through its gateway, the wearable acknowledges it and streams 1 s chunks.
"""
import base64
import binascii
import json
import sys
from pathlib import Path
from typing import Annotated, Any, Literal, Union
from uuid import UUID

from pydantic import (AwareDatetime, BaseModel, ConfigDict, Field, PrivateAttr, RootModel, ValidationError,
                      model_validator)

MAX_SAMPLES = 65536  # about 3 minutes at 360 Hz; one alert is a few seconds
MAX_CHUNK_SAMPLES = 2000  # one telemetry chunk: 1 s at up to 2000 SPS
RECORDING_MIN_S, RECORDING_MAX_S = 10, 300  # Iteration 5, D-5


def decode_samples(samples: str, n_samples: int) -> bytes:
    """n_samples little-endian int16 values, Base64 with padding: the bytes, or ValueError."""
    try:
        raw = base64.b64decode(samples, validate=True)
    except binascii.Error as error:
        raise ValueError(f"samples are not Base64: {error}") from error
    if len(raw) != 2 * n_samples:
        raise ValueError(f"samples decode to {len(raw)} bytes, n_samples needs {2 * n_samples}")
    return raw


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Screening(Contract):
    label: str = Field(min_length=1, max_length=64, description="The wearable's TinyDL screening label")
    confidence: float = Field(ge=0, le=1)
    model: str = Field(min_length=1, max_length=64, description="Model name and version")


class AlertPayload(Contract):
    """alert-payload-v1, published by a wearable on mm/fixed/{device_id}/alert (D6)."""
    model_config = ConfigDict(title="alert-payload-v1")

    v: Literal[1]
    msg_id: UUID = Field(description="Makes a QoS 1 redelivery idempotent")
    seq: int = Field(ge=0, le=2**63 - 1, description="Per-device counter; shows gaps")
    type: Literal["alert"]
    fs_hz: int = Field(ge=1, le=2000, description="Sampling rate")
    lead: str = Field(min_length=1, max_length=16, examples=["MLII"])
    n_samples: int = Field(ge=1, le=MAX_SAMPLES)
    encoding: Literal["int16le-base64"]
    samples: str = Field(max_length=(MAX_SAMPLES * 2 + 2) // 3 * 4,
                         description="n_samples little-endian int16 values, Base64 with padding")
    screening: Screening
    segment_start: AwareDatetime = Field(description="Time of the first sample")
    sent_at: AwareDatetime | None = Field(None, description="Benchmark only; never used in a security decision")

    @model_validator(mode="after")
    def samples_match_count(self):
        decode_samples(self.samples, self.n_samples)
        return self

    def decoded(self) -> bytes:
        return decode_samples(self.samples, self.n_samples)


class StatusPayload(Contract):
    """status-v1: presence. A gateway forwards its wearables' presence on mm/fixed/{device_id}/status
    and reports its own on mm/gateway/{gateway_id}/status; the adapter also builds one from EMQX's
    connect and disconnect events for each gateway."""
    model_config = ConfigDict(title="status-v1")

    v: Literal[1]
    state: Literal["online", "offline"]
    reason: str | None = Field(None, min_length=1, max_length=64,
                               description='Why it went offline; "mode_switch" before the wearable changes path')
    revocation_version: int | None = Field(
        None, ge=0, le=2**63 - 1,
        description="A gateway's own status only: the revocation-list-v1 version it enforces (D16)")
    sent_at: AwareDatetime | None = Field(None, description="Benchmark only")


class IdsEventPayload(Contract):
    """ids-event-v1, published by a gateway on mm/gateway/{gateway_id}/ids_event."""
    model_config = ConfigDict(title="ids-event-v1")

    v: Literal[1]
    msg_id: UUID = Field(description="Makes a QoS 1 redelivery idempotent; stored as the event id")
    ts: AwareDatetime = Field(description="Time of the detection")
    device_id: UUID | None = Field(None, description="The registered device the traffic concerned, if any")
    mode: Literal["ids", "ips"]
    predicted_class: str = Field(min_length=1, max_length=64)
    outcome: str = Field(min_length=1, max_length=64)
    action: str | None = Field(None, min_length=1, max_length=64, description="IPS mode only: the mitigation applied")
    action_result: str | None = Field(None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def only_ips_acts(self):
        if self.mode == "ids" and (self.action is not None or self.action_result is not None):
            raise ValueError("IDS mode detects and logs only; action and action_result are for IPS mode")
        return self


class RevokedDevice(Contract):
    device_id: UUID
    status: Literal["suspended", "revoked"]
    since: AwareDatetime = Field(description="When the wearable got this status")


class RevokedCertificate(Contract):
    device_id: UUID = Field(description="An active wearable that holds another, valid certificate")
    fingerprint: str = Field(pattern=r"^[0-9A-F]{64}$", description="SHA-256 of the certificate, upper-case hex")
    not_after: AwareDatetime | None = Field(description="Dropped from the list once expired; null: no expiry recorded")


class RevocationList(Contract):
    """revocation-list-v1 (D16): the wearables every gateway must refuse. Retained on
    mm/revocations/wearables, published only by the cloud. Always the full list; a gateway keeps a
    list only if its version is newer than the one it holds."""
    model_config = ConfigDict(title="revocation-list-v1")

    v: Literal[1]
    version: int = Field(ge=1, le=2**63 - 1, description="Goes up with every change to the list")
    issued_at: AwareDatetime
    devices: list[RevokedDevice] = Field(description="Suspended or revoked wearables")
    certificates: list[RevokedCertificate] = Field(
        description="Revoked, unexpired certificates of wearables that are not on `devices`")


class EcgStart(Contract):
    v: Literal[1]
    command_id: UUID = Field(description="Also the recording's id: telemetry-v1 carries it as recording_id")
    type: Literal["ecg_start"]
    duration_s: int = Field(ge=RECORDING_MIN_S, le=RECORDING_MAX_S,
                            description="The wearable stops on its own after this long")
    issued_at: AwareDatetime
    expires_at: AwareDatetime = Field(description="The wearable refuses the command after this time")


class EcgStop(Contract):
    v: Literal[1]
    command_id: UUID
    type: Literal["ecg_stop"]
    recording_id: UUID = Field(description="The ecg_start command_id of the recording to stop")
    issued_at: AwareDatetime
    expires_at: AwareDatetime


class Command(RootModel[Annotated[Union[EcgStart, EcgStop], Field(discriminator="type")]]):
    """command-v1, published by the cloud on mm/fixed/{device_id}/command; the wearable's gateway
    republishes it on its local broker. QoS 1, not retained. A wearable remembers its last few
    command_ids, so a redelivery gets the same ack again and starts nothing."""
    model_config = ConfigDict(title="command-v1")


class CommandAck(Contract):
    """command-ack-v1, published by a wearable on mm/fixed/{device_id}/command_ack, QoS 1."""
    model_config = ConfigDict(title="command-ack-v1")

    v: Literal[1]
    command_id: UUID
    status: Literal["accepted", "rejected"]
    reason: Literal["busy", "expired", "invalid", "unsupported", "not_ready", "unknown_recording"] | None = Field(
        None, description="Rejected only: busy (a recording is running), expired, invalid, unsupported (unknown "
                          "type), not_ready (no clock or no ECG), unknown_recording (a stop for another recording)")
    sent_at: AwareDatetime | None = Field(None, description="Benchmark only")

    @model_validator(mode="after")
    def reason_only_when_rejected(self):
        if (self.status == "rejected") != (self.reason is not None):
            raise ValueError("a rejected command has a reason, an accepted one has none")
        return self


class Telemetry(Contract):
    """telemetry-v1, published by a wearable on mm/fixed/{device_id}/telemetry, QoS 1: one chunk of
    an on-demand recording. (recording_id, seq) identifies a chunk; a gap in seq is a skipped chunk."""
    model_config = ConfigDict(title="telemetry-v1")

    v: Literal[1]
    recording_id: UUID = Field(description="The ecg_start command_id")
    seq: int = Field(ge=0, le=2**31 - 1, description="0 for the first chunk, then +1 per chunk")
    recording_start: AwareDatetime = Field(description="Time of the recording's first sample")
    first_sample: int = Field(ge=0, le=2**31 - 1,
                              description="Index of this chunk's first sample in the recording; its time is "
                                          "recording_start + first_sample / fs_hz")
    fs_hz: int = Field(ge=1, le=2000)
    lead: str = Field(min_length=1, max_length=16, examples=["II"])
    sensor: str = Field(min_length=1, max_length=16, examples=["ADS1292"])
    counts_per_mv: int = Field(ge=1, le=32767, description="Scale of the int16 samples")
    n_samples: int = Field(ge=1, le=MAX_CHUNK_SAMPLES)
    encoding: Literal["int16le-base64"]
    samples: str = Field(max_length=(MAX_CHUNK_SAMPLES * 2 + 2) // 3 * 4,
                         description="n_samples little-endian int16 values, Base64 with padding")
    leads_off: int = Field(ge=0, description="How many samples of this chunk were taken with leads off")
    final: bool = Field(description="The recording's last chunk")
    end_reason: Literal["stop_command", "duration", "sensor_error"] | None = Field(
        None, description="Only on the final chunk")
    sent_at: AwareDatetime | None = Field(None, description="Benchmark only")

    @model_validator(mode="after")
    def consistent(self):
        decode_samples(self.samples, self.n_samples)
        if self.leads_off > self.n_samples:
            raise ValueError("leads_off is more than n_samples")
        if self.final != (self.end_reason is not None):
            raise ValueError("end_reason is given exactly when final is true")
        return self

    def decoded(self) -> bytes:
        return decode_samples(self.samples, self.n_samples)


# What each kind of device may send, and the payload contract of each message type.
MESSAGES: dict[str, dict[str, type[Contract]]] = {
    "wearable": {"alert": AlertPayload, "status": StatusPayload, "telemetry": Telemetry, "command_ack": CommandAck},
    "fixed_gateway": {"status": StatusPayload, "ids_event": IdsEventPayload},
}


class Hops(Contract):
    sent_at: AwareDatetime | None = None
    broker_at: AwareDatetime
    adapter_at: AwareDatetime


class Ingest(Contract):
    """ingest-v1 (D7): the only message the ingestion API accepts. A new protocol means a new
    adapter producing it."""
    model_config = ConfigDict(title="ingest-v1")

    device_id: UUID = Field(description="The device the message is about: the wearable, or the gateway itself")
    device_type: Literal["wearable", "fixed_gateway"]
    auth_method: Literal["x509_mtls", "ecdh_envelope"]
    attested_by: UUID | None = Field(description="The gateway the broker says published it (D1); null on the mobile path")
    authenticated: bool
    auth_metadata: dict[str, Any] = Field(default_factory=dict, description="Benchmark and debugging only")
    msg_type: Literal["alert", "status", "ids_event", "telemetry", "command_ack"]
    received_at: AwareDatetime = Field(description="When the cloud received it (the broker's time on the fixed path)")
    hops: Hops
    payload: dict[str, Any] = Field(description="One of the payload contracts, by msg_type")
    _message: Contract = PrivateAttr()

    @model_validator(mode="after")
    def payload_matches_type(self):
        contract = MESSAGES[self.device_type].get(self.msg_type)
        if contract is None:
            raise ValueError(f"a {self.device_type} does not send {self.msg_type}")
        try:
            self._message = contract.model_validate(self.payload)
        except ValidationError as error:
            raise ValueError(f"payload: {describe(error)}") from None
        return self

    @property
    def message(self) -> Contract:
        return self._message


def describe(error: ValidationError) -> str:
    """One line per problem, for logs: `field.path: message`."""
    def line(item: dict) -> str:
        message = item["msg"].removeprefix("Value error, ")
        return f"{'.'.join(str(part) for part in item['loc'])}: {message}" if item["loc"] else message
    return "; ".join(line(item) for item in error.errors(include_url=False))


# --- the shared schema files -------------------------------------------------------------------

PAYLOADS = {"alert-payload-v1": AlertPayload, "status-v1": StatusPayload, "ids-event-v1": IdsEventPayload,
            "telemetry-v1": Telemetry, "command-ack-v1": CommandAck}
# What the cloud sends, not ingests.
ON_DEMAND = {"command-v1": Command}


def schemas() -> dict[str, dict]:
    files = {name: model.model_json_schema()
             for name, model in {**PAYLOADS, "ingest-v1": Ingest, "revocation-list-v1": RevocationList,
                                 **ON_DEMAND}.items()}
    files["ingest-v1"]["properties"]["payload"] = {
        "description": "alert-payload-v1 (msg_type alert), status-v1 (status), ids-event-v1 (ids_event), "
                       "telemetry-v1 (telemetry) or command-ack-v1 (command_ack)",
        "anyOf": [{"$ref": f"{name}.schema.json"} for name in PAYLOADS],
    }
    return {name: {"$schema": "https://json-schema.org/draft/2020-12/schema", "$id": f"{name}.schema.json", **schema}
            for name, schema in files.items()}


def render(schema: dict) -> str:
    return json.dumps(schema, indent=2) + "\n"


def schema_dir() -> Path:
    """shared/contracts/ of the repository (the API image has only the package)."""
    return Path(__file__).resolve().parents[3] / "shared" / "contracts"


def write(directory: Path) -> None:
    for name, schema in schemas().items():
        (directory / f"{name}.schema.json").write_text(render(schema))


if __name__ == "__main__":
    write(Path(sys.argv[1]) if len(sys.argv) > 1 else schema_dir())
