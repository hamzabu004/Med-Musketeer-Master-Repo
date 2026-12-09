"use client";

import { useState } from "react";
import type { Alert, PatientSummary, Person } from "@/api/types";
import { useData } from "@/auth/session";
import { DateRangePicker, TruncatedNote, useDateRange } from "@/components/ui/date-range";
import { Field, Select } from "@/components/ui/form";
import { Notice } from "@/components/ui/notice";
import { Loaded } from "@/components/ui/page-state";
import { PageIntro } from "@/components/ui/page-intro";
import { useResource } from "@/lib/use-resource";
import { AlertTable } from "../care/alert-table";
import { ALERT_LIMIT } from "../care/limits";
import { ALERT_POLL_MS, usePolling } from "../care/use-polling";
import { useAcknowledge } from "./use-acknowledge";
import { useCareContext, useCareNames } from "./care-context";

export function DoctorAlerts() {
  const { data } = useData();
  const [show, setShow] = useState<"open" | "all">("open");
  const [openedAt] = useState(() => Date.now());
  const context = useCareContext();
  const range = useDateRange();
  const alerts = useResource(() => data.care.alerts({ unacknowledged: show === "open", limit: ALERT_LIMIT, ...range.query }), [show, range.query]);
  usePolling(alerts.reload, ALERT_POLL_MS);
  const { acknowledge, isPending, notice } = useAcknowledge(alerts.reload);

  return (
    <section className="mx-auto max-w-7xl space-y-5">
      <PageIntro title="Alerts" description="Your patients' alerts, newest first. Acknowledge each one after reviewing it." />
      <div className="flex flex-wrap items-end gap-3 rounded-[var(--radius-md)] border border-[var(--color-border)] bg-[var(--color-surface)] p-4">
        <Field label="Show" className="w-44">
          <Select value={show} onChange={(e) => setShow(e.target.value as "open" | "all")}>
            <option value="open">Unacknowledged</option>
            <option value="all">All alerts</option>
          </Select>
        </Field>
        <DateRangePicker choice={range.choice} onChange={range.setChoice} />
      </div>
      <Notice notice={notice} />
      <Loaded resource={context} label="Loading your patients">
        {({ patients, people }) => (
          <Loaded resource={alerts} label="Loading alerts">
            {(list) => (
              <Inbox
                alerts={list}
                patients={patients}
                people={people}
                openedAt={openedAt}
                onAcknowledge={acknowledge}
                isPending={isPending}
                empty={{
                  title: show === "open" ? "Nothing to acknowledge" : "No alerts",
                  description: `No ${show === "open" ? "unacknowledged alerts" : "alerts"} ${range.phrase}.`,
                }}
              />
            )}
          </Loaded>
        )}
      </Loaded>
    </section>
  );
}

function Inbox({ alerts, patients, people, openedAt, onAcknowledge, isPending, empty }: {
  alerts: Alert[];
  patients: PatientSummary[];
  people: Person[];
  openedAt: number;
  onAcknowledge: (alert: Alert) => void;
  isPending: (alert: Alert) => boolean;
  empty: { title: string; description: string };
}) {
  const names = useCareNames(patients, people);
  const fresh = alerts.filter((a) => !a.acknowledged_at && Date.parse(a.created_at) > openedAt).length;
  return (
    <>
      <p className="text-sm font-medium text-[var(--color-critical)]" aria-live="polite">
        {fresh > 0 && `${fresh} new ${fresh === 1 ? "alert" : "alerts"}`}
      </p>
      <TruncatedNote shown={alerts.length} limit={ALERT_LIMIT} />
      <AlertTable
        alerts={alerts}
        patientName={names.patient}
        detailHref={(a) => `/doctor/alerts/${a.alert_id}`}
        acknowledgedBy={names.person}
        onAcknowledge={onAcknowledge}
        isPending={isPending}
        empty={empty}
      />
    </>
  );
}
