"use client";

import { useMemo, useState } from "react";
import type { ListQuery } from "@/services/contracts";
import { dayKey } from "@/lib/date-time";
import { Field, Select, TextInput } from "./form";

/** Which records a list shows: a recent period, or the days between two dates (both included). */
export type RangeChoice = { preset: "7d" | "30d" | "90d" } | { preset: "custom"; from: string; to: string };

const DAY_MS = 86_400_000;
/** Pakistan Standard Time has no daylight saving, so a day starts at this offset all year. */
const OFFSET = "+05:00";
const PRESET_DAYS = { "7d": 7, "30d": 30, "90d": 90 } as const;
const PRESET_LABELS = { "7d": "Last 7 days", "30d": "Last 30 days", "90d": "Last 90 days" } as const;

export const DEFAULT_RANGE: RangeChoice = { preset: "7d" };

const startOf = (day: string) => `${day}T00:00:00${OFFSET}`;

/** The API's time window for a choice. A preset counts today as its last day, so "Last 7 days"
 * starts at midnight six days ago; a custom range runs to the end of its last day. */
export function rangeQuery(choice: RangeChoice, now = Date.now()): Pick<ListQuery, "since" | "until"> {
  if (choice.preset === "custom") {
    return { since: startOf(choice.from), until: new Date(Date.parse(startOf(choice.to)) + DAY_MS).toISOString() };
  }
  return { since: startOf(dayKey(now - (PRESET_DAYS[choice.preset] - 1) * DAY_MS)) };
}

export function rangeLabel(choice: RangeChoice): string {
  if (choice.preset !== "custom") return PRESET_LABELS[choice.preset];
  const format = (day: string) =>
    new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", year: "numeric", timeZone: "Asia/Karachi" }).format(new Date(startOf(day)));
  return choice.from === choice.to ? format(choice.from) : `${format(choice.from)} – ${format(choice.to)}`;
}

/** The period inside a sentence: "in the last 7 days", "on 3 Dec 2026", "from 1 Dec 2026 to 9 Dec 2026". */
export function rangePhrase(choice: RangeChoice): string {
  if (choice.preset !== "custom") return `in the ${rangeLabel(choice).toLowerCase()}`;
  const [from, to] = rangeLabel(choice).split(" – ");
  return to ? `from ${from} to ${to}` : `on ${from}`;
}

/** The chosen period and its API window. The window is fixed when the choice changes, so polling
 * keeps asking for the same records. */
export function useDateRange(initial: RangeChoice = DEFAULT_RANGE) {
  const [choice, setChoice] = useState<RangeChoice>(initial);
  const key = JSON.stringify(choice);
  const query = useMemo(() => rangeQuery(JSON.parse(key) as RangeChoice), [key]);
  return { choice, setChoice, query, label: rangeLabel(choice), phrase: rangePhrase(choice) };
}

/** Chooses the period a list covers: three recent periods, or a custom range of dates. */
export function DateRangePicker({ choice, onChange }: { choice: RangeChoice; onChange: (choice: RangeChoice) => void }) {
  const [today] = useState(() => dayKey(Date.now()));
  const [draft, setDraft] = useState(() =>
    choice.preset === "custom" ? { from: choice.from, to: choice.to } : { from: dayKey(Date.now() - 29 * DAY_MS), to: dayKey(Date.now()) },
  );
  const valid = draft.from !== "" && draft.to !== "" && draft.from <= draft.to;

  const pick = (value: string) => {
    if (value === "custom") onChange({ preset: "custom", ...draft });
    else onChange({ preset: value as "7d" | "30d" | "90d" });
  };
  const edit = (next: { from: string; to: string }) => {
    setDraft(next);
    if (next.from && next.to && next.from <= next.to) onChange({ preset: "custom", ...next });
  };

  return (
    <div className="flex flex-wrap items-end gap-3">
      <Field label="Period" className="w-44">
        <Select value={choice.preset} onChange={(e) => pick(e.target.value)}>
          <option value="7d">Last 7 days</option>
          <option value="30d">Last 30 days</option>
          <option value="90d">Last 90 days</option>
          <option value="custom">Custom range</option>
        </Select>
      </Field>
      {choice.preset === "custom" && (
        <>
          <Field label="From" className="w-40">
            <TextInput type="date" value={draft.from} max={draft.to || today} onChange={(e) => edit({ ...draft, from: e.target.value })} />
          </Field>
          <Field label="To" className="w-40">
            <TextInput type="date" value={draft.to} min={draft.from} max={today} onChange={(e) => edit({ ...draft, to: e.target.value })} />
          </Field>
          {!valid && <p className="pb-2 text-sm text-[var(--color-critical)]">The start date must be on or before the end date.</p>}
        </>
      )}
    </div>
  );
}

/** Said under a list that came back full: older records in the period were left out. */
export function TruncatedNote({ shown, limit }: { shown: number; limit: number }) {
  if (shown < limit) return null;
  return <p className="text-sm text-[var(--color-text-muted)]">Showing the newest {limit}. Choose a shorter period to see older records.</p>;
}
