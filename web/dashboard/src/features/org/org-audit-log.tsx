"use client";

import { useState } from "react";
import { useData } from "@/auth/session";
import { DateRangePicker, TruncatedNote, useDateRange } from "@/components/ui/date-range";
import { Field, Select } from "@/components/ui/form";
import { Loaded } from "@/components/ui/page-state";
import { PageIntro } from "@/components/ui/page-intro";
import { loadPeople, NAMES_UNAVAILABLE } from "@/lib/people";
import { useResource } from "@/lib/use-resource";
import { OrgAuditTable } from "./org-audit-table";

/** The API's largest page of audit rows. */
export const AUDIT_LIMIT = 1000;

const KINDS = [
  ["", "All changes"],
  ["account", "Accounts"],
  ["doctor", "Doctor assignments"],
  ["wearable", "Wearables"],
  ["disorder", "Disorders"],
  ["patient", "Exports"],
  ["grant", "Device grants"],
  ["organisation", "Organisation"],
] as const;

export function OrgAuditLog() {
  const { data } = useData();
  const [kind, setKind] = useState("");
  const range = useDateRange();
  const resource = useResource(async () => {
    const [events, patients, { people, named }] = await Promise.all([
      data.org.audit({ limit: AUDIT_LIMIT, ...range.query }), data.patients(), loadPeople(data.directory),
    ]);
    return { events, patients, people, named };
  }, [range.query], { keep: true });

  return (
    <section className="mx-auto max-w-7xl space-y-5">
      <PageIntro
        title="Audit log"
        description="Changes in your organisation and who made them"
      />
      <div className="flex flex-wrap items-end gap-3">
        <Field label="Show" className="w-56">
          <Select value={kind} onChange={(e) => setKind(e.target.value)}>
            {KINDS.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </Select>
        </Field>
        <DateRangePicker choice={range.choice} onChange={range.setChoice} />
      </div>
      <Loaded resource={resource} label="Loading the audit log">
        {({ events, patients, people, named }) => (
          <>
            {!named && <p className="text-xs text-[var(--color-text-muted)]">{NAMES_UNAVAILABLE}</p>}
            <TruncatedNote shown={events.length} limit={AUDIT_LIMIT} />
            <OrgAuditTable events={events.filter((e) => !kind || e.action.startsWith(`${kind}.`))} patients={patients} people={people} empty={`No changes ${range.phrase}.`} />
          </>
        )}
      </Loaded>
    </section>
  );
}
