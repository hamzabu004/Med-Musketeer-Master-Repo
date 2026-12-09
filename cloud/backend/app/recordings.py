"""On-demand ECG recordings (Iteration 5): a doctor starts and stops a live recording of a patient's
wearable; the doctor and the patient watch it as it arrives.

A recording is an ecg_start command; its command_id is the recording's id. Starting one checks that
the patient's wearable is issued, active and granted, and reachable now on the fixed path (the
mobile path is not built): its current gateway's newest connectivity event, and the wearable's on
that gateway, are both `online`. The command is committed first and then published through EMQX's
REST API with a 15 s message expiry (command-v1). If the publish fails, it is marked expired with
reason `not_delivered`. The wearable's ack (command-ack-v1) and chunks (telemetry-v1) arrive through
ingestion (app.ingest), which builds the recording segment.

State, derived from the command:
- requested: sent, no ack and no chunk yet;
- streaming: acked (or a chunk came), not ended;
- ended: it ended, with end_reason stop_command, duration, sensor_error (the wearable's final chunk),
  lost (no chunk for 15 s), or wearable_offline;
- rejected: the wearable refused it (`reason`); expired: no answer before expires_at, or not
  delivered (`reason`).

The sweeper (RecordingSweeper, every few seconds) expires unanswered commands and ends recordings
whose chunks stopped, or which ran past their duration. Who may do what (D9, Iteration 5 D-10):
start and stop, the patient's current doctor; list and watch, that doctor and the patient.
"""
import asyncio
import base64
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.auth import CareReader, Doctor, Principal
from app.care import Chunk
from app.contracts import RECORDING_MAX_S, RECORDING_MIN_S
from app.db import http_error, many, not_found, one
from app.emqx_api import EmqxError
from app.organisation import patient_in_scope

log = logging.getLogger(__name__)

router = APIRouter(tags=["recordings"])

COMMAND_TTL = timedelta(seconds=15)  # Iteration 5, D-5
LOST_AFTER = timedelta(seconds=15)  # no chunk for this long: the stream is lost
DURATION_GRACE = timedelta(seconds=30)  # past duration_s by this much: ended
LIST_LIMIT = 50

State = Literal["requested", "streaming", "ended", "rejected", "expired"]


class RecordingRequest(BaseModel):
    duration_s: int = Field(60, ge=RECORDING_MIN_S, le=RECORDING_MAX_S)


class Recording(BaseModel):
    recording_id: UUID
    patient_id: UUID
    device_id: UUID
    requested_by: UUID
    created_at: datetime
    duration_s: int
    state: State
    reason: str | None  # rejected or expired: why
    end_reason: str | None
    ended_at: datetime | None
    stopped_by: UUID | None
    segment_id: UUID | None
    fs_hz: int | None
    counts_per_mv: int | None
    lead: str | None
    sensor: str | None
    started_at: datetime | None  # the first sample
    elapsed_s: float | None  # seconds of ECG received so far
    last_seq: int | None


class RecordingDetail(Recording):
    chunks: list[Chunk]


RECORDING_SQL = """
    SELECT c.command_id AS recording_id, c.patient_id, c.device_id, c.issued_by AS requested_by, c.created_at,
           (c.params->>'duration_s')::int AS duration_s, c.status, c.reason, c.end_reason, c.ended_at,
           c.stopped_by, g.segment_id, g.fs_hz, g.counts_per_mv, g.lead, g.sensor, g.started_at,
           extract(epoch FROM g.ended_at - g.started_at)::float AS elapsed_s,
           (SELECT max(k.seq) FROM ecg_chunks k WHERE k.segment_id = g.segment_id) AS last_seq
    FROM commands c
    LEFT JOIN ecg_segments g ON g.command_id = c.command_id AND g.kind = 'recording'
    WHERE c.type = 'ecg_start'
"""


def state_of(row: dict) -> State:
    if row["status"] == "rejected":
        return "rejected"
    if row["status"] == "expired":
        return "expired"
    if row["ended_at"] is not None:
        return "ended"
    return "streaming" if row["status"] == "acked" else "requested"


def view(row: dict) -> dict:
    return {**row, "state": state_of(row)}


async def recording_row(conn: AsyncConnection, recording_id: UUID) -> dict | None:
    return await one(conn, RECORDING_SQL + " AND c.command_id = :r", r=recording_id)


async def visible_recording(conn: AsyncConnection, principal: Principal, recording_id: UUID) -> dict:
    """The recording if the caller may see its patient; 404 otherwise, as for the patient itself."""
    row = await recording_row(conn, recording_id)
    if row is None:
        raise not_found("recording")
    await patient_in_scope(conn, principal, row["patient_id"])
    return row


def command_payload(command_id: UUID, kind: str, issued_at: datetime, expires_at: datetime, **fields) -> str:
    return json.dumps({"v": 1, "command_id": str(command_id), "type": kind, **fields,
                       "issued_at": issued_at.isoformat(), "expires_at": expires_at.isoformat()})


async def deliver(request: Request, command_id: UUID, device_id: UUID, payload: str) -> bool:
    """Publishes a committed command; on failure marks it expired (not_delivered). True if published."""
    emqx = getattr(request.app.state, "emqx", None)
    try:
        if emqx is None:
            raise EmqxError("EMQX's API is not configured")
        await emqx.publish(f"mm/fixed/{device_id}/command", payload, expiry_s=int(COMMAND_TTL.total_seconds()))
        return True
    except EmqxError as error:
        log.warning("command %s not delivered: %s", command_id, error)
        async with request.app.state.engine.begin() as conn:
            await conn.execute(text("""
                UPDATE commands SET status = 'expired', reason = 'not_delivered' WHERE command_id = :c AND status = 'sent'
            """), {"c": command_id})
        return False


async def reachable_wearable(conn: AsyncConnection, doctor: Principal, patient_id: UUID) -> dict:
    """The patient's wearable, locked, if a command can reach it now; 409 with the reason otherwise."""
    wearable = await one(conn, """
        SELECT d.device_id, d.status, d.current_mode, d.current_gateway_id
        FROM device_assignments a
        JOIN devices d ON d.device_id = a.device_id
        JOIN device_grants g ON g.device_id = a.device_id AND g.revoked_at IS NULL AND g.org_id = :org
        WHERE a.patient_id = :p AND a.unassigned_at IS NULL
        FOR UPDATE OF d
    """, p=patient_id, org=doctor.org_id)
    if wearable is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "the patient has no wearable")
    if wearable["status"] != "active":
        raise HTTPException(status.HTTP_409_CONFLICT, f"the wearable is {wearable['status']}")
    gateway = wearable["current_gateway_id"]
    if wearable["current_mode"] != "fixed" or gateway is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "the wearable is not reachable on the fixed path")
    newest = await one(conn, """
        SELECT (SELECT state FROM connectivity_events WHERE device_id = :g AND gateway_id = :g
                ORDER BY at DESC LIMIT 1) AS gateway_state,
               (SELECT state FROM connectivity_events WHERE device_id = :d AND gateway_id = :g
                ORDER BY at DESC LIMIT 1) AS wearable_state
    """, g=gateway, d=wearable["device_id"])
    if newest["gateway_state"] != "online" or newest["wearable_state"] != "online":
        raise HTTPException(status.HTTP_409_CONFLICT, "the wearable is not reachable on the fixed path")
    return wearable


@router.post("/patients/{patient_id}/recordings", response_model=Recording, status_code=status.HTTP_201_CREATED)
async def start_recording(patient_id: UUID, body: RecordingRequest, doctor: Doctor, request: Request):
    """Doctor: start a live recording of their patient's wearable for duration_s (10 to 300 s)."""
    command_id, issued_at = uuid4(), datetime.now(UTC)
    expires_at = issued_at + COMMAND_TTL
    try:
        async with request.app.state.engine.begin() as conn:
            await patient_in_scope(conn, doctor, patient_id, lock=True)
            wearable = await reachable_wearable(conn, doctor, patient_id)
            device_id = wearable["device_id"]
            if await one(conn, """
                SELECT 1 FROM commands WHERE device_id = :d AND type = 'ecg_start' AND ended_at IS NULL
                AND status IN ('sent', 'acked')
            """, d=device_id):
                raise HTTPException(status.HTTP_409_CONFLICT, "a recording of this wearable is already open")
            await conn.execute(text("""
                INSERT INTO commands (command_id, device_id, issued_by, type, path, patient_id, params, expires_at,
                                      created_at)
                VALUES (:c, :d, :u, 'ecg_start', 'fixed', :p, CAST(:params AS jsonb), :exp, :at)
            """), {"c": command_id, "d": device_id, "u": doctor.user_id, "p": patient_id,
                   "params": json.dumps({"duration_s": body.duration_s}), "exp": expires_at, "at": issued_at})
    except IntegrityError as error:  # a concurrent start won the one-open-recording index
        raise http_error(error) from error
    await deliver(request, command_id, device_id, command_payload(command_id, "ecg_start", issued_at, expires_at,
                                                                  duration_s=body.duration_s))
    log.info("recording %s of %s requested by %s for %s s", command_id, device_id, doctor.user_id, body.duration_s)
    async with request.app.state.engine.connect() as conn:
        return view(await recording_row(conn, command_id))


@router.get("/patients/{patient_id}/recordings", response_model=list[Recording])
async def patient_recordings(patient_id: UUID, principal: CareReader, request: Request):
    """Doctor (their patient) and patient (self): recordings, newest first."""
    async with request.app.state.engine.connect() as conn:
        await patient_in_scope(conn, principal, patient_id)
        rows = await many(conn, RECORDING_SQL + " AND c.patient_id = :p ORDER BY c.created_at DESC LIMIT :n",
                          p=patient_id, n=LIST_LIMIT)
    return [view(row) for row in rows]


@router.get("/recordings/{recording_id}", response_model=RecordingDetail)
async def recording_detail(recording_id: UUID, principal: CareReader, request: Request,
                           after_seq: int | None = Query(None, ge=-1)):
    """The recording's state. With after_seq, also its chunks after that seq (-1: from the start), for
    a live view that polls once a second."""
    async with request.app.state.engine.connect() as conn:
        row = await visible_recording(conn, principal, recording_id)
        chunks = []
        if after_seq is not None and row["segment_id"] is not None:
            chunks = await many(conn, """
                SELECT seq, ts, n_samples, samples FROM ecg_chunks WHERE segment_id = :g AND seq > :after
                ORDER BY seq, ts
            """, g=row["segment_id"], after=after_seq)
    return {**view(row), "chunks": [{**c, "samples": base64.b64encode(c["samples"]).decode()} for c in chunks]}


@router.post("/recordings/{recording_id}/stop", response_model=Recording)
async def stop_recording(recording_id: UUID, doctor: Doctor, request: Request):
    """Doctor: stop an open recording of their patient. The wearable sends what it has and ends it."""
    command_id, issued_at = uuid4(), datetime.now(UTC)
    expires_at = issued_at + COMMAND_TTL
    async with request.app.state.engine.begin() as conn:
        start = await one(conn, """
            SELECT patient_id, device_id, status, ended_at FROM commands
            WHERE command_id = :r AND type = 'ecg_start' FOR UPDATE
        """, r=recording_id)
        if start is None:
            raise not_found("recording")
        await patient_in_scope(conn, doctor, start["patient_id"])
        if start["ended_at"] is not None or start["status"] not in ("sent", "acked"):
            raise HTTPException(status.HTTP_409_CONFLICT, "the recording is not open")
        await conn.execute(text("""
            INSERT INTO commands (command_id, device_id, issued_by, type, path, patient_id, ref_command_id,
                                  expires_at, created_at)
            VALUES (:c, :d, :u, 'ecg_stop', 'fixed', :p, :r, :exp, :at)
        """), {"c": command_id, "d": start["device_id"], "u": doctor.user_id, "p": start["patient_id"],
               "r": recording_id, "exp": expires_at, "at": issued_at})
        await conn.execute(text("UPDATE commands SET stopped_by = :u WHERE command_id = :r"),
                           {"u": doctor.user_id, "r": recording_id})
    await deliver(request, command_id, start["device_id"], command_payload(
        command_id, "ecg_stop", issued_at, expires_at, recording_id=str(recording_id)))
    log.info("recording %s stop requested by %s", recording_id, doctor.user_id)
    async with request.app.state.engine.connect() as conn:
        return view(await recording_row(conn, recording_id))


# --- the sweeper -------------------------------------------------------------------------------

SWEEP_SQL = {
    # A command nobody answered in time: the wearable never got it, or its ack was lost.
    "expired": """
        UPDATE commands SET status = 'expired', reason = coalesce(reason, 'no_answer')
        WHERE status = 'sent' AND expires_at < now()
    """,
    # A stream whose chunks stopped: the wearable lost its connection, or its final chunk was lost.
    "lost": """
        UPDATE commands SET ended_at = now(), end_reason = 'lost'
        WHERE type = 'ecg_start' AND status = 'acked' AND ended_at IS NULL
          AND coalesce(last_chunk_at, acked_at) < now() - CAST(:lost AS interval)
    """,
    # A stream that ran past its duration without a final chunk.
    "duration": """
        UPDATE commands SET ended_at = now(), end_reason = 'duration'
        WHERE type = 'ecg_start' AND status = 'acked' AND ended_at IS NULL
          AND acked_at + make_interval(secs => (params->>'duration_s')::int) + CAST(:grace AS interval) < now()
    """,
}


async def sweep(engine: AsyncEngine) -> dict[str, int]:
    counts = {}
    async with engine.begin() as conn:
        for name, sql in SWEEP_SQL.items():
            result = await conn.execute(text(sql), {"lost": f"{LOST_AFTER.total_seconds()} seconds",
                                                    "grace": f"{DURATION_GRACE.total_seconds()} seconds"})
            counts[name] = result.rowcount
    return counts


class RecordingSweeper:
    def __init__(self, engine: AsyncEngine, every_s: float = 5.0):
        self.engine = engine
        self.every_s = every_s

    async def run(self) -> None:
        while True:
            try:
                counts = await sweep(self.engine)
                if any(counts.values()):
                    log.info("recording sweep: %s", counts)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the sweeper must outlive a database outage
                log.exception("recording sweep failed")
            await asyncio.sleep(self.every_s)
