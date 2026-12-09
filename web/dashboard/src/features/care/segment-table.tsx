import Link from "next/link";
import { Fragment } from "react";
import type { Segment } from "@/api/types";
import { EmptyState } from "@/components/ui/empty-state";
import { byDay, DayRow, Table, Td, THead, Tr } from "@/components/ui/table";
import { formatTime } from "@/lib/date-time";
import { segmentTitle } from "./segment-viewer";

export function segmentSeconds(segment: Pick<Segment, "started_at" | "ended_at">): number | null {
  return segment.ended_at ? Math.round((Date.parse(segment.ended_at) - Date.parse(segment.started_at)) / 1000) : null;
}

export function SegmentTable({ segments, href, empty = "Recordings will appear here." }: { segments: Segment[]; href: (segment: Segment) => string; empty?: string }) {
  if (!segments.length) return <EmptyState title="No ECG recordings" description={empty} />;
  return (
    <Table label="ECG recordings" minWidth={560}>
      <THead columns={["Started", "Kind", "Length", ""]} />
      <tbody>
        {byDay(segments, (s) => s.started_at).map((group) => (
          <Fragment key={group.day}>
            <DayRow at={group.at} count={group.items.length} noun={["recording", "recordings"]} columns={4} />
            {group.items.map((s) => {
              const seconds = segmentSeconds(s);
              return (
                <Tr key={s.segment_id}>
                  <Td className="metric-number whitespace-nowrap">{formatTime(s.started_at)}</Td>
                  <Td>{segmentTitle(s)}</Td>
                  <Td className="metric-number">{seconds === null ? "Recording…" : `${seconds} s`}</Td>
                  <Td><Link href={href(s)} className="text-[var(--color-info)] underline">View ECG</Link></Td>
                </Tr>
              );
            })}
          </Fragment>
        ))}
      </tbody>
    </Table>
  );
}
