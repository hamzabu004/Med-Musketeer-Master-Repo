"use client";

import { useState } from "react";
import { useData } from "@/auth/session";
import { DateRangePicker, TruncatedNote, useDateRange } from "@/components/ui/date-range";
import { Field, Select } from "@/components/ui/form";
import { Loaded } from "@/components/ui/page-state";
import { PageIntro } from "@/components/ui/page-intro";
import { useResource } from "@/lib/use-resource";
import { AuditTable } from "./audit-table";

const KINDS = [
  ["", "All changes"],
  ["organisation", "Organisations"],
  ["account", "Accounts"],
  ["device", "Devices"],
  ["credential", "Credentials"],
  ["grant", "Grants"],
] as const;

const SYSTEM_AUDIT_LIMIT = 1000;

export function AuditLog() {
  const { data } = useData();
  const range = useDateRange();
  const resource = useResource(async () => {
    const [events, organisations] = await Promise.all([data.registry.audit({ limit: SYSTEM_AUDIT_LIMIT, ...range.query }), data.registry.organisations()]);
    return { events, organisations };
  }, [range.query], { keep: true });
  const [kind, setKind] = useState("");

  return (
    <section className="mx-auto max-w-7xl space-y-5">
      <PageIntro title="Audit log" description="Device and organisation changes, and who made them" />
      <div className="flex flex-wrap items-end gap-3">
        <Field label="Show" className="w-56">
          <Select value={kind} onChange={(e) => setKind(e.target.value)}>
            {KINDS.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </Select>
        </Field>
        <DateRangePicker choice={range.choice} onChange={range.setChoice} />
      </div>
      <Loaded resource={resource} label="Loading the audit log">
        {({ events, organisations }) => (
          <>
            <TruncatedNote shown={events.length} limit={SYSTEM_AUDIT_LIMIT} />
            <AuditTable events={events.filter((e) => !kind || e.action.startsWith(`${kind}.`))} organisations={organisations} empty={`No changes ${range.phrase}.`} />
          </>
        )}
      </Loaded>
    </section>
  );
}
