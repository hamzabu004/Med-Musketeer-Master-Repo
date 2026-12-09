import { afterEach, describe, expect, it, vi } from "vitest";
import { stripGeometry } from "@/components/charts/ecg-waveform";
import { beatLabel } from "@/lib/labels";
import { countLabel } from "./limits";
import { appendChunks, emptyBuffer } from "./live-ecg";
import { recordingState } from "./recording-panel";
import { encodeSamples } from "@/lib/ecg";
import { markRendered, RENDER_MARK } from "./render-mark";

describe("the ECG strip keeps paper proportions", () => {
  it("is 25 mm per second wide and whole large squares tall, at least 3 mV", () => {
    const flat = new Int16Array(3600); // 10 s at 360 Hz
    expect(stripGeometry(flat, 360)).toMatchObject({ seconds: 10, widthMm: 250, heightMm: 30 });
    const peaks = Int16Array.from({ length: 360 }, (_, i) => (i === 100 ? 400 : i === 200 ? -150 : 0)); // +2 mV, -0.75 mV at 200 counts/mV
    const g = stripGeometry(peaks, 360);
    expect(g.topMv).toBe(2.5);
    expect(g.bottomMv).toBe(-1);
    expect(g.heightMm).toBe(35);
  });
});

describe("TC-D15: a recording reads as its state", () => {
  const r = (state: string, extra: { reason?: string; end_reason?: string } = {}) =>
    recordingState({ state: state as never, reason: extra.reason ?? null, end_reason: extra.end_reason ?? null });
  it("is open while requested or streaming, closed otherwise, with the reason in words", () => {
    expect(r("requested")).toMatchObject({ label: "Sent to the wearable", open: true });
    expect(r("streaming")).toMatchObject({ label: "Streaming", open: true });
    expect(r("ended", { end_reason: "stop_command" })).toMatchObject({ label: "Ended: stopped", tone: "healthy", open: false });
    expect(r("ended", { end_reason: "lost" })).toMatchObject({ label: "Ended: connection lost", tone: "offline" });
    expect(r("rejected", { reason: "busy" })).toMatchObject({ label: "Refused: already recording", tone: "critical", open: false });
    expect(r("expired", { reason: "not_delivered" })).toMatchObject({ label: "Could not be sent", open: false });
    expect(r("expired", { reason: "no_answer" }).label).toBe("No answer from the wearable");
  });
});

describe("TC-D15: the live strip appends chunks in order", () => {
  const chunk = (seq: number, values: number[]) => ({ seq, ts: "2026-12-09T00:00:00Z", n_samples: values.length,
                                                       encoding: "int16le-base64" as const, samples: encodeSamples(values) });
  it("appends newer chunks, ignores repeats, and records gaps", () => {
    let buffer = appendChunks(emptyBuffer, [chunk(1, [3, 4]), chunk(0, [1, 2])]);
    expect(Array.from(buffer.samples)).toEqual([1, 2, 3, 4]);
    buffer = appendChunks(buffer, [chunk(1, [9, 9]), chunk(3, [7, 8])]);
    expect(Array.from(buffer.samples)).toEqual([1, 2, 3, 4, 7, 8]);
    expect(buffer).toMatchObject({ lastSeq: 3, missing: [2] });
    expect(appendChunks(buffer, [])).toBe(buffer);
  });
});

describe("the dashboard-render checkpoint", () => {
  afterEach(() => vi.restoreAllMocks());
  it("marks each alert once, with its id and creation time", () => {
    const mark = vi.spyOn(performance, "mark");
    const alert = { alert_id: "a-render-1", created_at: "2026-10-26T00:00:00Z" };
    markRendered([alert]);
    markRendered([alert]);
    expect(mark).toHaveBeenCalledTimes(1);
    expect(mark).toHaveBeenCalledWith(RENDER_MARK, { detail: { ...alert, backlog: true } }); // created before the page loaded
    markRendered([{ alert_id: "a-render-2", created_at: new Date(performance.timeOrigin + 1000).toISOString() }]);
    expect(mark).toHaveBeenLastCalledWith(RENDER_MARK, { detail: expect.objectContaining({ backlog: false }) });
  });
});

describe("classification labels", () => {
  it("names AAMI classes and passes others through", () => {
    expect(beatLabel("V")).toBe("Ventricular ectopic (V)");
    expect(beatLabel("custom")).toBe("custom");
    expect(beatLabel(null)).toBe("Not classified");
  });
});

describe("review findings (Phase 6)", () => {
  it("says when a count comes from a full, capped list", () => {
    expect(countLabel(999)).toBe("999");
    expect(countLabel(1000)).toBe("1000+");
  });
});
