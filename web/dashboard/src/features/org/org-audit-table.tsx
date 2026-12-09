import Link from "next/link";
import { Fragment } from "react";
import type { AuditEvent, PatientSummary, Person } from "@/api/types";
import { useData } from "@/auth/session";
import { EmptyState } from "@/components/ui/empty-state";
import { RecordId } from "@/components/ui/record-id";
import { byDay, DayRow, Table, Td, THead, Tr } from "@/components/ui/table";
import { formatTime } from "@/lib/date-time";
import { formatAuditDetails } from "@/lib/audit";
import { labelize } from "@/lib/labels";
import { peopleById, personName } from "@/lib/people";

/** Actions whose target is a patient (organisation.py audits them with target_id = patient_id). */
const PATIENT_ACTIONS = new Set(["doctor.assigned", "wearable.issued", "wearable.returned", "disorder.recorded", "patient.exported"]);

export interface AuditContext {
  people: Person[];
  patients: PatientSummary[];
}

export function OrgAuditTable({ events, people, patients, empty }: AuditContext & { events: AuditEvent[]; empty?: string }) {
  const { session } = useData();
  const byId = peopleById(people);
  const patientById = new Map(patients.map((p) => [p.patient_id, p]));
  const patientByUser = new Map(patients.filter((p) => p.user_id).map((p) => [p.user_id!, p]));
  const name = (userId: string) => personName(byId.get(userId));

  function target(event: AuditEvent): React.ReactNode {
    const id = event.target_id;
    if (!id) return "—";
    const patient = PATIENT_ACTIONS.has(event.action) ? patientById.get(id) : patientByUser.get(id);
    if (patient) {
      return <Link href={`/org/patients/${patient.patient_id}`} className="text-[var(--color-info)]">{patient.pseudonym}</Link>;
    }
    if (event.action.startsWith("account.")) return name(id) ?? <RecordId id={id} />;
    if (event.action.startsWith("organisation.")) return "This organisation";
    return <RecordId id={id} />;
  }

  function actor(event: AuditEvent): React.ReactNode {
    if (event.actor_id === session.userId) return "You";
    // The system administrator is outside the organisation, so the directory does not name them.
    return name(event.actor_id) ?? (event.scope === "registry" ? "System administrator" : <RecordId id={event.actor_id} />);
  }

  if (!events.length) return <EmptyState title="No changes yet" description={empty ?? "Changes in your organisation are logged here with who made them."} />;
  return (
    <Table label="Audit log" minWidth={820}>
      <THead columns={["Time", "Action", "Target", "By", "Details"]} />
      <tbody>
        {byDay(events, (e) => e.at).map((group) => (
          <Fragment key={group.day}>
            <DayRow at={group.at} count={group.items.length} noun={["change", "changes"]} columns={5} />
            {group.items.map((event) => (
              <Tr key={event.event_id}>
                <Td className="metric-number whitespace-nowrap">{formatTime(event.at)}</Td>
                <Td className="font-medium">{labelize(event.action)}</Td>
                <Td>{target(event)}</Td>
                <Td>{actor(event)}</Td>
                <Td className="text-xs text-[var(--color-text-muted)]">{formatAuditDetails(event, (key, id) => (key.endsWith("doctor_id") ? name(id) : null)) || "—"}</Td>
              </Tr>
            ))}
          </Fragment>
        ))}
      </tbody>
    </Table>
  );
}
