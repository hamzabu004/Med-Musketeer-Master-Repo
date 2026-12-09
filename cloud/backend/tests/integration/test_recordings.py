"""TC-C37 to TC-C40: on-demand ECG recordings at the API and ingestion, against the real database
(Iteration 5). EMQX's REST API is a fake that records what would be published; the full stack
(commands through EMQX to a test gateway) is TC-C41 in test_ingestion."""
import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.contracts import Command, EcgStart, EcgStop
from app.emqx_api import EmqxError
from app.recordings import sweep
from tests.integration.world import World, build_world
from tests.messages import command_ack_payload, ingest, status_payload, telemetry_payload

pytestmark = pytest.mark.integration

SECRET = "ingest-secret-for-tests-0123456789"
ADAPTER = {"Authorization": f"Bearer {SECRET}"}


class FakeEmqx:
    def __init__(self):
        self.published: list[tuple[str, str, int | None]] = []
        self.fail = False

    async def publish(self, topic, payload, *, expiry_s=None):
        if self.fail:
            raise EmqxError("POST /publish: HTTP 503")
        self.published.append((topic, payload, expiry_s))

    def commands(self) -> list:
        return [(topic, Command.model_validate_json(payload).root) for topic, payload, _ in self.published]


@pytest.fixture
def world(db) -> World:
    return build_world(db)


@pytest.fixture
def emqx() -> FakeEmqx:
    return FakeEmqx()


@pytest.fixture
def as_role(make_client, world, emqx):
    def client(principal):
        built = make_client(principal, ingest_secret=SECRET)
        built.app.state.emqx = emqx  # set by the lifespan; replaced after it ran
        return built
    return client


@pytest.fixture
def api(make_client):
    return make_client(None, ingest_secret=SECRET)


def wearable_of(db, patient_id) -> uuid.UUID:
    return db.scalar(text("SELECT device_id FROM device_assignments WHERE patient_id = :p AND unassigned_at IS NULL"),
                     {"p": patient_id})


def command_row(db, command_id) -> dict:
    return dict(db.execute(text("SELECT * FROM commands WHERE command_id = :c"), {"c": command_id}).mappings().one())


def start(as_role, world, duration_s=30, patient=None):
    return as_role(world.a.doctor).post(f"/patients/{patient or world.a.rec_patient_id}/recordings",
                                        json={"duration_s": duration_s})


def post(api, world, wearable, msg_type, payload, **kwargs):
    return api.post("/internal/ingest", headers=ADAPTER,
                    json=ingest(wearable, world.a.gateway, msg_type, payload, **kwargs))


# --- TC-C37: starting ----------------------------------------------------------------------------

def test_tc_c37_the_doctor_starts_a_recording_and_the_command_goes_to_its_wearable(as_role, world, emqx, db):
    response = start(as_role, world, 45)
    assert response.status_code == 201, response.text
    recording = response.json()
    wearable = wearable_of(db, world.a.rec_patient_id)
    assert recording["state"] == "requested" and recording["duration_s"] == 45
    assert recording["device_id"] == str(wearable) and recording["requested_by"] == str(world.a.doctor.user_id)
    [(topic, command)] = emqx.commands()
    assert topic == f"mm/fixed/{wearable}/command" and emqx.published[0][2] == 15
    assert isinstance(command, EcgStart) and str(command.command_id) == recording["recording_id"]
    assert command.duration_s == 45 and command.expires_at - command.issued_at == timedelta(seconds=15)


def test_tc_c37_another_doctor_gets_404(as_role, world):
    response = as_role(world.a.other_doctor).post(f"/patients/{world.a.rec_patient_id}/recordings",
                                                  json={"duration_s": 30})
    assert response.status_code == 404


@pytest.mark.parametrize("duration", [9, 301])
def test_tc_c37_the_duration_is_10_to_300_s(as_role, world, duration):
    assert start(as_role, world, duration).status_code == 422


@pytest.mark.parametrize("case", ["no wearable", "suspended wearable", "mobile path", "unknown path",
                                  "gateway offline", "wearable offline on the gateway", "already open"])
def test_tc_c37_a_wearable_that_cannot_be_reached_gives_409(as_role, world, db, emqx, case):
    wearable, gateway = wearable_of(db, world.a.rec_patient_id), world.a.gateway
    later = datetime.now(UTC) + timedelta(seconds=1)
    if case == "no wearable":
        db.execute(text("UPDATE device_assignments SET unassigned_at = now() WHERE device_id = :d"), {"d": wearable})
    elif case == "suspended wearable":
        db.execute(text("UPDATE devices SET status = 'suspended' WHERE device_id = :d"), {"d": wearable})
    elif case in ("mobile path", "unknown path"):
        db.execute(text("UPDATE devices SET current_mode = :m WHERE device_id = :d"),
                   {"m": case.split()[0], "d": wearable})
    elif case == "gateway offline":
        db.execute(text("INSERT INTO connectivity_events (device_id, gateway_id, state, at) VALUES (:g, :g, 'offline', :t)"),
                   {"g": gateway, "t": later})
    elif case == "wearable offline on the gateway":
        db.execute(text("INSERT INTO connectivity_events (device_id, gateway_id, state, at) VALUES (:d, :g, 'offline', :t)"),
                   {"d": wearable, "g": gateway, "t": later})
    elif case == "already open":
        assert start(as_role, world).status_code == 201
        emqx.published.clear()
    response = start(as_role, world)
    assert response.status_code == 409, response.text
    assert emqx.published == []


def test_tc_c37_a_command_that_cannot_be_published_expires_as_not_delivered(as_role, world, emqx, db):
    emqx.fail = True
    recording = start(as_role, world).json()
    assert (recording["state"], recording["reason"]) == ("expired", "not_delivered")
    emqx.fail = False
    assert start(as_role, world).status_code == 201  # it does not hold the wearable


# --- TC-C38: ingestion ---------------------------------------------------------------------------

def started(as_role, world, db, duration_s=30) -> tuple[str, uuid.UUID]:
    recording = start(as_role, world, duration_s).json()
    return recording["recording_id"], wearable_of(db, world.a.rec_patient_id)


def test_tc_c38_the_ack_and_chunks_build_one_recording_segment(as_role, api, world, db):
    recording, wearable = started(as_role, world, db)
    assert post(api, world, wearable, "command_ack", command_ack_payload(recording)).json()["status"] == "accepted"
    assert command_row(db, recording)["status"] == "acked"
    t0 = datetime.now(UTC) - timedelta(seconds=3)
    for seq in range(3):
        response = post(api, world, wearable, "telemetry", telemetry_payload(recording, seq, recording_start=t0))
        assert response.json()["result"] == "stored", response.text
    # A QoS 1 redelivery of a chunk and of the ack change nothing.
    again = post(api, world, wearable, "telemetry", telemetry_payload(recording, 1, recording_start=t0))
    assert again.json()["result"] == "duplicate"
    assert post(api, world, wearable, "command_ack", command_ack_payload(recording)).json()["result"] == "duplicate"
    segments = db.execute(text("SELECT * FROM ecg_segments WHERE command_id = :c"), {"c": recording}).mappings().all()
    assert len(segments) == 1 and segments[0]["kind"] == "recording"
    assert (segments[0]["fs_hz"], segments[0]["lead"], segments[0]["counts_per_mv"], segments[0]["sensor"]) == (
        500, "II", 200, "ADS1292")
    assert segments[0]["started_at"] == t0 and segments[0]["ended_at"] == t0 + timedelta(seconds=3)
    chunks = db.execute(text("SELECT seq, ts FROM ecg_chunks WHERE segment_id = :g ORDER BY seq"),
                        {"g": segments[0]["segment_id"]}).all()
    assert [(seq, ts - t0) for seq, ts in chunks] == [(n, timedelta(seconds=n)) for n in range(3)]
    detail = as_role(world.a.doctor).get(f"/recordings/{recording}").json()
    assert (detail["state"], detail["last_seq"], detail["elapsed_s"]) == ("streaming", 2, 3.0)


def test_tc_c38_the_first_chunk_counts_as_the_ack(as_role, api, world, db):
    recording, wearable = started(as_role, world, db)
    assert post(api, world, wearable, "telemetry", telemetry_payload(recording)).json()["result"] == "stored"
    assert command_row(db, recording)["status"] == "acked"


def test_tc_c38_a_rejection_is_recorded_and_its_chunks_refused(as_role, api, world, db):
    recording, wearable = started(as_role, world, db)
    post(api, world, wearable, "command_ack", command_ack_payload(recording, "rejected", reason="busy"))
    row = command_row(db, recording)
    assert (row["status"], row["reason"]) == ("rejected", "busy")
    assert as_role(world.a.doctor).get(f"/recordings/{recording}").json()["state"] == "rejected"
    assert post(api, world, wearable, "telemetry", telemetry_payload(recording)).status_code == 422


@pytest.mark.parametrize("case", ["another device's recording", "an ack for another device", "past the duration",
                                  "a future recording_start", "the wearable was reassigned", "another fs_hz",
                                  "after the final chunk"])
def test_tc_c38_chunks_and_acks_that_must_be_refused(as_role, api, world, db, case):
    recording, wearable = started(as_role, world, db, duration_s=10)
    post(api, world, wearable, "telemetry", telemetry_payload(recording, 0))
    other = world.a.wearable
    if case == "another device's recording":
        response = post(api, world, other, "telemetry", telemetry_payload(recording, 1))
    elif case == "an ack for another device":
        response = post(api, world, other, "command_ack", command_ack_payload(recording))
    elif case == "past the duration":
        response = post(api, world, wearable, "telemetry", telemetry_payload(recording, 16))
    elif case == "a future recording_start":
        response = post(api, world, wearable, "telemetry", telemetry_payload(
            recording, 1, recording_start=datetime.now(UTC) + timedelta(minutes=10)))
    elif case == "the wearable was reassigned":
        db.execute(text("UPDATE device_assignments SET unassigned_at = now() WHERE device_id IN (:d, :o)"),
                   {"d": wearable, "o": other})
        db.execute(text("INSERT INTO device_assignments (device_id, patient_id, issued_by) VALUES (:d, :p, :by)"),
                   {"d": wearable, "p": world.a.patient_id, "by": world.a.admin.user_id})
        response = post(api, world, wearable, "telemetry", telemetry_payload(recording, 1))
    elif case == "another fs_hz":
        response = post(api, world, wearable, "telemetry", telemetry_payload(recording, 1, fs_hz=250, n_samples=250,
                                                                             first_sample=500))
    else:
        post(api, world, wearable, "telemetry", telemetry_payload(recording, 1, final=True, end_reason="stop_command"))
        response = post(api, world, wearable, "telemetry", telemetry_payload(recording, 2))
    assert response.status_code == 422, response.text


# --- TC-C39: stopping and ending -----------------------------------------------------------------

def run_sweep(migrated) -> dict:
    async def once():
        engine = create_async_engine(migrated["api"])
        try:
            return await sweep(engine)
        finally:
            await engine.dispose()
    return asyncio.run(once())


def test_tc_c39_stop_publishes_ecg_stop_and_the_final_chunk_ends_it(as_role, api, world, db, emqx):
    recording, wearable = started(as_role, world, db)
    post(api, world, wearable, "telemetry", telemetry_payload(recording, 0))
    response = as_role(world.a.doctor).post(f"/recordings/{recording}/stop")
    assert response.status_code == 200 and response.json()["stopped_by"] == str(world.a.doctor.user_id)
    topic, stop = emqx.commands()[-1]
    assert topic == f"mm/fixed/{wearable}/command" and isinstance(stop, EcgStop)
    assert str(stop.recording_id) == recording
    assert command_row(db, stop.command_id)["ref_command_id"] == uuid.UUID(recording)
    post(api, world, wearable, "command_ack", command_ack_payload(stop.command_id))
    post(api, world, wearable, "telemetry", telemetry_payload(recording, 1, n_samples=137, final=True,
                                                              end_reason="stop_command"))
    detail = as_role(world.a.doctor).get(f"/recordings/{recording}").json()
    assert (detail["state"], detail["end_reason"]) == ("ended", "stop_command")
    assert as_role(world.a.patient).get(f"/recordings/{recording}").status_code == 404  # not their recording
    assert as_role(world.a.doctor).post(f"/recordings/{recording}/stop").status_code == 409


def test_tc_c39_another_doctor_cannot_stop(as_role, world):
    assert as_role(world.a.other_doctor).post(f"/recordings/{world.a.recording}/stop").status_code == 404


def test_tc_c39_the_sweeper_expires_unanswered_commands_and_ends_silent_streams(as_role, api, world, db, migrated):
    unanswered, _ = started(as_role, world, db)
    db.execute(text("UPDATE commands SET expires_at = now() - interval '1 s' WHERE command_id = :c"), {"c": unanswered})
    db.execute(text("UPDATE commands SET last_chunk_at = now() - interval '16 s' WHERE command_id = :c"),
               {"c": world.a.recording})
    run_sweep(migrated)  # the app's own sweeper may have done it already: check the rows
    assert (command_row(db, unanswered)["status"], command_row(db, unanswered)["reason"]) == ("expired", "no_answer")
    assert command_row(db, world.a.recording)["end_reason"] == "lost"


def test_tc_c39_a_stream_past_its_duration_is_ended(world, db, migrated):
    db.execute(text("""UPDATE commands SET acked_at = now() - interval '91 s', last_chunk_at = now()
                       WHERE command_id = :c"""), {"c": world.a.recording})  # 60 s + 30 s grace
    run_sweep(migrated)
    assert command_row(db, world.a.recording)["end_reason"] == "duration"


def test_tc_c39_the_wearable_going_offline_ends_its_recording(api, world, db):
    post(api, world, world.a.wearable, "status", status_payload("offline"))
    row = command_row(db, world.a.recording)
    assert row["end_reason"] == "wearable_offline" and row["ended_at"] is not None


# --- TC-C40: watching ----------------------------------------------------------------------------

def test_tc_c40_after_seq_returns_only_newer_chunks_for_the_doctor_and_the_patient(as_role, api, world, db):
    t0 = datetime.now(UTC) - timedelta(seconds=5)
    recording = str(world.a.recording)
    for seq in (1, 2, 3):  # the world's recording has chunk 0
        post(api, world, world.a.wearable, "telemetry", telemetry_payload(recording, seq, recording_start=t0))
    for principal in (world.a.doctor, world.a.patient):
        everything = as_role(principal).get(f"/recordings/{recording}", params={"after_seq": -1}).json()
        newer = as_role(principal).get(f"/recordings/{recording}", params={"after_seq": 1}).json()
        none = as_role(principal).get(f"/recordings/{recording}").json()
        assert [c["seq"] for c in everything["chunks"]] == [0, 1, 2, 3]
        assert [c["seq"] for c in newer["chunks"]] == [2, 3]
        assert none["chunks"] == []
    listed = as_role(world.a.patient).get(f"/patients/{world.a.patient_id}/recordings").json()
    assert [r["recording_id"] for r in listed] == [recording]


@pytest.mark.parametrize("who", ["another doctor", "another patient", "another organisation's doctor"])
def test_tc_c40_others_get_404(as_role, world, who):
    principal = {"another doctor": world.a.other_doctor, "another patient": world.b.patient,
                 "another organisation's doctor": world.b.doctor}[who]
    assert as_role(principal).get(f"/recordings/{world.a.recording}").status_code == 404
    assert as_role(principal).get(f"/patients/{world.a.patient_id}/recordings").status_code == 404
