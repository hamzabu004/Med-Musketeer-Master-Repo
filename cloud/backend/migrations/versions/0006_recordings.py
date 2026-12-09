"""On-demand ECG recordings (Iteration 5).

- commands: the doctor's ecg_start and ecg_stop commands. An ecg_start's command_id is the
  recording's id (telemetry-v1 recording_id). New columns: the patient it was for, its parameters
  (duration_s), when it expires, the start an ecg_stop refers to, the reason of a rejection or of a
  failed delivery, when and why the recording ended, who stopped it, and when its last chunk came.
  status gains 'rejected' (the wearable's command-ack-v1).
- At most one open recording per wearable: an ecg_start that is sent or acked and has not ended.
- ecg_segments: counts_per_mv and sensor of the samples (NULL on alert segments stored before this
  revision: 200 counts/mV), and one recording segment per ecg_start.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-09
"""
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

UPGRADE = [
    "ALTER TABLE commands ADD COLUMN patient_id uuid REFERENCES patients (patient_id)",
    "ALTER TABLE commands ADD COLUMN params jsonb NOT NULL DEFAULT '{}'::jsonb",
    "ALTER TABLE commands ADD COLUMN expires_at timestamptz",
    "ALTER TABLE commands ADD COLUMN ref_command_id uuid REFERENCES commands (command_id)",
    "ALTER TABLE commands ADD COLUMN reason text",
    "ALTER TABLE commands ADD COLUMN ended_at timestamptz",
    "ALTER TABLE commands ADD COLUMN end_reason text",
    "ALTER TABLE commands ADD COLUMN stopped_by uuid REFERENCES users (user_id)",
    "ALTER TABLE commands ADD COLUMN last_chunk_at timestamptz",
    "ALTER TABLE commands DROP CONSTRAINT commands_status_check",
    "ALTER TABLE commands ADD CONSTRAINT commands_status_check CHECK (status IN ('sent', 'acked', 'rejected', 'expired'))",
    """ALTER TABLE commands ADD CONSTRAINT commands_type_check
       CHECK (type IN ('ecg_start', 'ecg_stop'))""",
    """ALTER TABLE commands ADD CONSTRAINT commands_stop_refers_to_start
       CHECK ((type = 'ecg_stop') = (ref_command_id IS NOT NULL))""",
    """ALTER TABLE commands ADD CONSTRAINT commands_end_reason_check
       CHECK (end_reason IS NULL OR end_reason IN ('stop_command', 'duration', 'sensor_error', 'lost',
                                                    'wearable_offline'))""",
    """CREATE UNIQUE INDEX commands_one_open_recording ON commands (device_id)
       WHERE type = 'ecg_start' AND ended_at IS NULL AND status IN ('sent', 'acked')""",
    "CREATE INDEX commands_patient_created ON commands (patient_id, created_at DESC)",
    "CREATE INDEX commands_pending ON commands (status, expires_at) WHERE status = 'sent'",
    "ALTER TABLE ecg_segments ADD COLUMN counts_per_mv smallint CHECK (counts_per_mv > 0)",
    "ALTER TABLE ecg_segments ADD COLUMN sensor text",
    "CREATE UNIQUE INDEX ecg_segments_one_per_recording ON ecg_segments (command_id) WHERE kind = 'recording'",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in [
        "DROP INDEX ecg_segments_one_per_recording",
        "ALTER TABLE ecg_segments DROP COLUMN sensor",
        "ALTER TABLE ecg_segments DROP COLUMN counts_per_mv",
        "DROP INDEX commands_pending",
        "DROP INDEX commands_patient_created",
        "DROP INDEX commands_one_open_recording",
        "ALTER TABLE commands DROP CONSTRAINT commands_end_reason_check",
        "ALTER TABLE commands DROP CONSTRAINT commands_stop_refers_to_start",
        "ALTER TABLE commands DROP CONSTRAINT commands_type_check",
        "ALTER TABLE commands DROP CONSTRAINT commands_status_check",
        "UPDATE commands SET status = 'expired' WHERE status = 'rejected'",
        "ALTER TABLE commands ADD CONSTRAINT commands_status_check CHECK (status IN ('sent', 'acked', 'expired'))",
        *(f"ALTER TABLE commands DROP COLUMN {column}" for column in (
            "last_chunk_at", "stopped_by", "end_reason", "ended_at", "reason", "ref_command_id", "expires_at",
            "params", "patient_id")),
    ]:
        op.execute(statement)
