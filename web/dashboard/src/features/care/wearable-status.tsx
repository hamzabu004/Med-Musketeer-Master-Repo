import type { OrgDevice } from "@/api/types";
import { Card } from "@/components/ui/card";
import { RecordId } from "@/components/ui/record-id";
import { Status, statusTone } from "@/components/ui/status";
import { formatAgo, formatDateTime } from "@/lib/date-time";
import { connectionLabel, labelize } from "@/lib/labels";

/** What the cloud knows of a wearable: registry status, the path it last used, and when it last
 * heard from it. No online/offline verdict: a quiet wearable may have switched path, or its gateway
 * may be unreachable (stack.md, liveness), and how the paths reconcile is still open. */
export function WearableStatus({ wearable }: { wearable: OrgDevice | null }) {
  if (!wearable) {
    return (
      <Card className="p-4">
        <h3 className="font-medium">Wearable</h3>
        <p className="mt-1 text-sm text-[var(--color-text-muted)]">No wearable issued, so ECG is not being monitored.</p>
      </Card>
    );
  }
  return (
    <Card className="space-y-2 p-4">
      <div className="flex items-center justify-between gap-2">
        <h3 className="font-medium">Wearable <RecordId id={wearable.device_id} /></h3>
        <Status label={labelize(wearable.status)} tone={statusTone(wearable.status)} />
      </div>
      <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
        <dt className="text-[var(--color-text-muted)]">Connected through</dt>
        <dd>{connectionLabel(wearable.current_mode)}</dd>
        <dt className="text-[var(--color-text-muted)]">Last heard from</dt>
        <dd title={wearable.last_seen ? formatDateTime(wearable.last_seen) : undefined}>{formatAgo(wearable.last_seen)}</dd>
      </dl>
      {wearable.status !== "active" && <p className="text-sm text-[var(--color-warning)]">The wearable is {wearable.status}, so no new ECG is arriving.</p>}
    </Card>
  );
}
