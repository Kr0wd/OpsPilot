import { useEffect, useState } from "react";
import type { Evidence, EvidenceKind } from "../types";
import { Badge, Empty, formatTime } from "../ui";

const TABS: { kind: EvidenceKind; label: string }[] = [
  { kind: "log", label: "Logs" },
  { kind: "metric", label: "Metrics" },
  { kind: "trace", label: "Traces" },
];

export interface Focus {
  ids: Set<string>;
  nonce: number; // changes on every request so repeating the same click re-triggers
}

const text = (v: unknown) => (typeof v === "string" || typeof v === "number" ? String(v) : "");

export function EvidencePanel({ evidence, focus }: { evidence: Evidence[]; focus: Focus | null }) {
  const [tab, setTab] = useState<EvidenceKind>(() => TABS.find((t) => evidence.some((e) => e.kind === t.kind))?.kind ?? "log");

  useEffect(() => {
    if (!focus) return;
    const first = evidence.find((e) => focus.ids.has(e.id));
    if (!first) return;
    setTab(first.kind);
    // The row only exists once its tab has rendered.
    requestAnimationFrame(() => document.getElementById(`evidence-${first.id}`)?.scrollIntoView?.({ block: "center", behavior: "smooth" }));
  }, [focus, evidence]);

  if (evidence.length === 0) return <Empty title="No evidence collected">No error signals were found in the time range.</Empty>;
  const items = evidence.filter((e) => e.kind === tab);
  return (
    <>
      <div className="tabs" role="tablist" aria-label="Evidence type">
        {TABS.map((t) => (
          <button key={t.kind} role="tab" aria-selected={tab === t.kind} className="tab" onClick={() => setTab(t.kind)}>
            {t.label} <span className="count">{evidence.filter((e) => e.kind === t.kind).length}</span>
          </button>
        ))}
      </div>
      <div role="tabpanel">
        {items.length === 0 ? (
          <Empty title={`No ${tab} evidence`} />
        ) : (
          <ul className="stack tight">
            {items.map((e) => (
              <EvidenceRow key={e.id} e={e} highlighted={!!focus?.ids.has(e.id)} />
            ))}
          </ul>
        )}
      </div>
    </>
  );
}

function EvidenceRow({ e, highlighted }: { e: Evidence; highlighted: boolean }) {
  const d = e.data;
  return (
    <li id={`evidence-${e.id}`} className={`evidence ${highlighted ? "highlight" : ""}`} aria-current={highlighted || undefined}>
      <div className="evidence-main">
        {e.kind === "log" && (
          <>
            <Badge tone={`level-${text(d.level).toLowerCase()}`}>{text(d.level) || "LOG"}</Badge>
            <code>{text(d.service)}</code>
            <span className="msg">{text(d.message)}</span>
            <span className="muted small">
              ×{text(d.count)} · {formatTime(text(d.first))}
            </span>
          </>
        )}
        {e.kind === "metric" && <code className="msg">{e.summary}</code>}
        {e.kind === "trace" && (
          <>
            <code>{text(d.trace_id).slice(0, 8)}</code>
            <span className="msg">{e.summary.replace(/^trace \w+: /, "")}</span>
            <span className="muted small">{Array.isArray(d.services) ? d.services.join(" → ") : ""}</span>
          </>
        )}
      </div>
      <details>
        <summary>
          <span className="muted small">Raw data · {e.source_query}</span>
        </summary>
        <pre>{JSON.stringify(e.data, null, 2)}</pre>
      </details>
    </li>
  );
}
