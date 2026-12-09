"use client";

import Link from "next/link";
import { useCallback, useState } from "react";
import type { Recording } from "@/api/types";
import { userMessage } from "@/api/errors";
import { useData } from "@/auth/session";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Field, Select } from "@/components/ui/form";
import { Notice } from "@/components/ui/notice";
import { Status, type StatusTone } from "@/components/ui/status";
import { Unavailable } from "@/components/ui/unavailable";
import { isAvailable } from "@/config/capabilities";
import { formatAgo } from "@/lib/date-time";
import { useAction } from "@/lib/use-action";
import { useResource } from "@/lib/use-resource";
import { isOpen, LiveEcg } from "./live-ecg";
import { usePolling } from "./use-polling";

const END_REASONS: Record<string, string> = {
  stop_command: "stopped",
  duration: "finished",
  sensor_error: "sensor error",
  lost: "connection lost",
  wearable_offline: "wearable went offline",
};

const REJECT_REASONS: Record<string, string> = {
  busy: "already recording",
  expired: "the request arrived too late",
  not_ready: "the wearable was not ready",
  invalid: "invalid request",
  unsupported: "not supported by its firmware",
  unknown_recording: "not the current recording",
};

export function recordingState(r: Pick<Recording, "state" | "reason" | "end_reason">): { label: string; tone: StatusTone; open: boolean } {
  switch (r.state) {
    case "requested":
      return { label: "Sent to the wearable", tone: "info", open: true };
    case "streaming":
      return { label: "Streaming", tone: "warning", open: true };
    case "ended": {
      const why = END_REASONS[r.end_reason ?? ""] ?? r.end_reason ?? "ended";
      return { label: `Ended: ${why}`, tone: r.end_reason === "lost" || r.end_reason === "sensor_error" ? "offline" : "healthy", open: false };
    }
    case "rejected":
      return { label: `Refused: ${REJECT_REASONS[r.reason ?? ""] ?? r.reason ?? "refused"}`, tone: "critical", open: false };
    default:
      return { label: r.reason === "not_delivered" ? "Could not be sent" : "No answer from the wearable", tone: "offline", open: false };
  }
}

function progress(r: Recording): string {
  return r.elapsed_s === null ? `${r.duration_s} s` : `${Math.floor(r.elapsed_s)} / ${r.duration_s} s`;
}

const DURATIONS = [["30", "30 seconds"], ["60", "1 minute"], ["120", "2 minutes"], ["300", "5 minutes"]] as const;

function Recordings({ patientId, hasWearable, segmentHref }: { patientId: string; hasWearable: boolean; segmentHref: (segmentId: string) => string }) {
  const { data } = useData();
  const { busy, notice, run } = useAction();
  const [duration, setDuration] = useState("60");
  const [confirmStop, setConfirmStop] = useState(false);
  const resource = useResource(() => data.recordings.list(patientId), [patientId]);
  const recordings = resource.status === "ready" ? resource.data : [];
  const current = recordings[0];
  const open = current !== undefined && isOpen(current.state);
  // Until the list is read, a recording may be open: starting waits for it.
  const blocked = resource.status !== "ready" || open;
  const reload = resource.reload;
  // The live strip reads the recording every second; the list follows when its state changes.
  const onLiveState = useCallback((detail: Recording) => {
    if (current && detail.recording_id === current.recording_id && detail.state !== current.state) reload();
  }, [current, reload]);

  async function start() {
    if (await run("start", () => data.recordings.start(patientId, Number(duration)), "Sent to the wearable.")) reload();
  }

  async function stop() {
    if (!current) return;
    setConfirmStop(false);
    if (await run("stop", () => data.recordings.stop(current.recording_id), "Stop sent to the wearable.")) reload();
  }

  return (
    <Card className="space-y-3 p-4">
      <h3 className="font-semibold">Live ECG</h3>
      <p className="text-sm text-[var(--color-text-muted)]">
        Asks the patient&apos;s wearable to stream ECG for a set time. You and the patient see it about 2 to 3 seconds behind live, and it is kept as a recording.
      </p>
      {hasWearable ? (
        <div className="flex flex-wrap items-end gap-3">
          <Field label="Length">
            <Select value={duration} onChange={(e) => setDuration(e.target.value)} disabled={blocked}>
              {DURATIONS.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </Select>
          </Field>
          <Button type="button" disabled={busy !== null || blocked} onClick={() => void start()}>
            {open ? "Recording in progress" : "Start recording"}
          </Button>
          {open && (confirmStop ? (
            <>
              <Button type="button" variant="danger" disabled={busy !== null} onClick={() => void stop()}>Confirm stop</Button>
              <Button type="button" variant="secondary" onClick={() => setConfirmStop(false)}>Keep recording</Button>
            </>
          ) : (
            <Button type="button" variant="secondary" disabled={busy !== null} onClick={() => setConfirmStop(true)}>Stop recording</Button>
          ))}
        </div>
      ) : (
        <p className="text-sm text-[var(--color-warning)]">The patient has no wearable issued, so no recording can be started.</p>
      )}
      <Notice notice={notice} />
      {resource.status === "error" && (
        <p role="alert" className="text-sm text-[var(--color-critical)]">
          Could not read the recordings: {userMessage(resource.error)}{" "}
          <button type="button" className="underline" onClick={reload}>Try again</button>
        </p>
      )}
      {current && (open || current.state === "ended") && (
        <div className="space-y-2 border-t border-[var(--color-border)] pt-3">
          <p className="flex flex-wrap items-center gap-3 text-sm">
            <Status label={recordingState(current).label} tone={recordingState(current).tone} />
            <span className="metric-number">{progress(current)}</span>
          </p>
          <LiveEcg key={current.recording_id} recordingId={current.recording_id} onState={onLiveState} />
        </div>
      )}
      {recordings.length > 0 && (
        <ul className="divide-y divide-[var(--color-border)] text-sm" aria-label="Recent recordings">
          {recordings.slice(0, 5).map((r) => {
            const state = recordingState(r);
            return (
              <li key={r.recording_id} className="flex flex-wrap items-center justify-between gap-2 py-2">
                <span>{r.duration_s} s, {formatAgo(r.created_at)}</span>
                <span className="flex items-center gap-3">
                  <Status label={state.label} tone={state.tone} />
                  {r.segment_id && !state.open && <Link href={segmentHref(r.segment_id)} className="text-[var(--color-info)] underline">View ECG</Link>}
                </span>
              </li>
            );
          })}
        </ul>
      )}
    </Card>
  );
}

export function RecordingPanel(props: { patientId: string; hasWearable: boolean; segmentHref: (segmentId: string) => string }) {
  if (!isAvailable("ecgRequests")) {
    return <Unavailable feature="Live ECG" reason="The cloud does not serve live ECG recordings yet. Alert segments below are real." />;
  }
  return <Recordings {...props} />;
}

export const PATIENT_POLL_MS = 5_000;

/** The patient's own view (D-10): a recording their doctor started, live and read-only, while it is open. */
export function PatientLiveRecording({ patientId }: { patientId: string }) {
  const { data } = useData();
  const resource = useResource(() => data.recordings.list(patientId), [patientId]);
  const current = resource.status === "ready" ? resource.data[0] : undefined;
  const reload = resource.reload;
  const onLiveState = useCallback((detail: Recording) => {
    if (!isOpen(detail.state)) reload();
  }, [reload]);
  // A recording the doctor starts while this page is open shows up within PATIENT_POLL_MS.
  usePolling(reload, PATIENT_POLL_MS);
  if (!isAvailable("ecgRequests") || !current || !isOpen(current.state)) return null;
  return (
    <Card className="space-y-2 p-4">
      <h3 className="font-semibold">Your doctor is recording your ECG</h3>
      <p className="flex flex-wrap items-center gap-3 text-sm">
        <Status label={recordingState(current).label} tone={recordingState(current).tone} />
        <span className="metric-number">{progress(current)}</span>
      </p>
      <LiveEcg key={current.recording_id} recordingId={current.recording_id} onState={onLiveState} />
    </Card>
  );
}
