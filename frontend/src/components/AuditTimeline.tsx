import type { AuditEntry } from "../types";
import { Empty, formatTime, humanize } from "../ui";

/** The one-line facts worth showing for an audit entry. */
function facts(d: Record<string, unknown>): string[] {
  const out: string[] = [];
  if (typeof d.action === "string") out.push(`${humanize(d.action)}${typeof d.target === "string" ? ` on ${d.target}` : ""}`);
  for (const key of ["outcome", "risk", "comment", "reason", "result", "error", "service", "severity"]) {
    const v = d[key];
    if ((typeof v === "string" && v) || typeof v === "number") out.push(`${humanize(key)}: ${v}`);
  }
  return out;
}

export function AuditTimeline({ entries }: { entries: AuditEntry[] }) {
  if (entries.length === 0) return <Empty title="No audit history yet" />;
  return (
    <ol className="timeline">
      {entries.map((a) => (
        <li key={a.id}>
          <div className="timeline-head">
            <strong>{humanize(a.event)}</strong>
            <span className="muted small">
              {a.actor} · {formatTime(a.created_at)}
            </span>
          </div>
          {facts(a.details).map((f) => (
            <div key={f} className="muted small">
              {f}
            </div>
          ))}
        </li>
      ))}
    </ol>
  );
}
