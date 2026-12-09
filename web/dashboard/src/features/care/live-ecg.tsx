"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { Chunk, RecordingDetail } from "@/api/types";
import { userMessage } from "@/api/errors";
import { useData } from "@/auth/session";
import { ECGWaveform } from "@/components/charts/ecg-waveform";
import { decodeSamples } from "@/lib/ecg";
import { usePolling } from "./use-polling";

/** How much of the recording the live strip shows: the newest seconds. */
export const LIVE_WINDOW_S = 10;
export const LIVE_POLL_MS = 1_000;

/** The samples received so far, in seq order, and the seqs that never arrived (chunks the wearable
 * skipped when its outbox was full). */
export interface LiveBuffer {
  samples: Int16Array;
  lastSeq: number;
  missing: number[];
}

export const emptyBuffer: LiveBuffer = { samples: new Int16Array(0), lastSeq: -1, missing: [] };

/** Appends chunks newer than the buffer's last seq. Chunks may come in any order; older or repeated
 * ones are ignored. A seq gap is recorded as missing, and the strip simply joins the two sides. */
export function appendChunks(buffer: LiveBuffer, chunks: readonly Chunk[]): LiveBuffer {
  const newer = [...chunks].filter((c) => c.seq > buffer.lastSeq).sort((a, b) => a.seq - b.seq);
  if (!newer.length) return buffer;
  const parts = newer.map((c) => decodeSamples(c.samples).subarray(0, c.n_samples));
  const out = new Int16Array(buffer.samples.length + parts.reduce((n, p) => n + p.length, 0));
  out.set(buffer.samples);
  let offset = buffer.samples.length;
  const missing = [...buffer.missing];
  let last = buffer.lastSeq;
  newer.forEach((chunk, i) => {
    for (let seq = last + 1; seq < chunk.seq; seq++) missing.push(seq);
    out.set(parts[i], offset);
    offset += parts[i].length;
    last = chunk.seq;
  });
  return { samples: out, lastSeq: last, missing };
}

export function isOpen(state: RecordingDetail["state"]): boolean {
  return state === "requested" || state === "streaming";
}

/** A recording as it arrives: polls once a second while it is open, shows the newest
 * LIVE_WINDOW_S at the recording's own scale. `onState` hears about every state read. Render it
 * with `key={recordingId}`, so another recording starts from an empty strip. */
export function LiveEcg({ recordingId, onState }: { recordingId: string; onState?: (recording: RecordingDetail) => void }) {
  const { data } = useData();
  const [buffer, setBuffer] = useState<LiveBuffer>(emptyBuffer);
  const [recording, setRecording] = useState<RecordingDetail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const lastSeq = useRef(-1);
  const busy = useRef(false);
  const onStateRef = useRef(onState);
  useEffect(() => {
    onStateRef.current = onState;
  }, [onState]);

  const read = useCallback(async () => {
    if (busy.current) return;
    busy.current = true;
    try {
      const detail = await data.recordings.get(recordingId, lastSeq.current);
      setBuffer((current) => {
        const next = appendChunks(current, detail.chunks);
        lastSeq.current = next.lastSeq;
        return next;
      });
      setRecording(detail);
      setError(null);
      onStateRef.current?.(detail);
    } catch (e) {
      setError(userMessage(e));
    } finally {
      busy.current = false;
    }
  }, [data, recordingId]);

  useEffect(() => {
    void read();
  }, [read]);
  const open = recording === null || isOpen(recording.state);
  usePolling(open ? read : noop, LIVE_POLL_MS);

  const fs = recording?.fs_hz ?? 0;
  const shown = fs ? buffer.samples.subarray(Math.max(0, buffer.samples.length - LIVE_WINDOW_S * fs)) : buffer.samples;
  const seconds = fs ? buffer.samples.length / fs : 0;
  return (
    <div className="space-y-2" aria-live="polite">
      {fs && shown.length ? (
        <ECGWaveform samples={shown} fsHz={fs} countsPerMv={recording?.counts_per_mv ?? undefined}
                     label={`Live ECG, last ${Math.min(LIVE_WINDOW_S, Math.round(seconds))} s`} />
      ) : (
        <p className="text-sm text-[var(--color-text-muted)]">
          {recording?.state === "requested" || recording === null ? "Waiting for the wearable to start streaming…" : "No ECG was received."}
        </p>
      )}
      <p className="text-xs text-[var(--color-text-muted)]">
        {seconds ? `${seconds.toFixed(0)} s received` : ""}
        {recording?.lead ? ` · lead ${recording.lead}` : ""}
        {recording?.sensor ? ` · ${recording.sensor}` : ""}
        {buffer.missing.length ? ` · ${buffer.missing.length} s missing (the link was slow)` : ""}
        {open && recording ? " · updates every second" : ""}
      </p>
      {error && <p role="alert" className="text-sm text-[var(--color-critical)]">Could not read the recording: {error}</p>}
    </div>
  );
}

const noop = () => {};
