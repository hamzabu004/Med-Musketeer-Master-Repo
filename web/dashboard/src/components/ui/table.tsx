import type { HTMLAttributes, TdHTMLAttributes, ThHTMLAttributes } from "react";
import { dayKey, formatDay } from "@/lib/date-time";
import { cn } from "@/lib/cn";

/** A bordered table that scrolls sideways inside its own box on narrow screens, never the page.
 * `relative`: absolutely positioned content (screen-reader text) stays inside the scrolling box;
 * without it, it escapes and widens the page, and phones zoom out to fit. */
export function Table({ label, minWidth = 720, children }: { label: string; minWidth?: number; children: React.ReactNode }) {
  return (
    <div className="relative overflow-x-auto rounded-[var(--radius-md)] border border-[var(--color-border)] bg-[var(--color-surface)]">
      <table className="w-full border-collapse text-sm" style={{ minWidth }} aria-label={label}>
        {children}
      </table>
    </div>
  );
}

export function THead({ columns }: { columns: string[] }) {
  return (
    <thead className="bg-[var(--color-surface-subtle)] text-left text-[var(--color-text-muted)]">
      <tr>
        {columns.map((column) => (
          <th key={column} scope="col" className="px-3 py-2 font-medium">
            {column}
          </th>
        ))}
      </tr>
    </thead>
  );
}

export function Tr({ className, ...props }: HTMLAttributes<HTMLTableRowElement>) {
  return <tr className={cn("border-t border-[var(--color-border)] align-top", className)} {...props} />;
}

export function Td({ className, ...props }: TdHTMLAttributes<HTMLTableCellElement>) {
  return <td className={cn("px-3 py-3", className)} {...props} />;
}

export function Th({ className, ...props }: ThHTMLAttributes<HTMLTableCellElement>) {
  return <th className={cn("px-3 py-3 text-left font-medium", className)} {...props} />;
}

/** Records split into calendar days (Pakistan time), keeping their order: newest first stays newest first. */
export function byDay<T>(items: T[], timeOf: (item: T) => string): { day: string; at: string; items: T[] }[] {
  const days: { day: string; at: string; items: T[] }[] = [];
  for (const item of items) {
    const day = dayKey(timeOf(item));
    const last = days.at(-1);
    if (last?.day === day) last.items.push(item);
    else days.push({ day, at: timeOf(item), items: [item] });
  }
  return days;
}

/** The heading row of a day's records inside a table: "Today", "Yesterday" or the date, and a count. */
export function DayRow({ at, count, noun, columns }: { at: string; count: number; noun: [string, string]; columns: number }) {
  return (
    <tr className="border-t border-[var(--color-border)] bg-[var(--color-bg)]">
      <th scope="rowgroup" colSpan={columns} className="px-3 pb-2 pt-4 text-left font-medium">
        {formatDay(at)}
        <span className="ml-2 text-xs font-normal text-[var(--color-text-muted)]">
          {count} {count === 1 ? noun[0] : noun[1]}
        </span>
      </th>
    </tr>
  );
}
