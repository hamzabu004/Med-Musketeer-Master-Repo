export function Skeleton({ className = "" }: { className?: string }) {
  return <div className={`rounded-[var(--radius-sm)] bg-[var(--color-surface-subtle)] ${className}`} />;
}
