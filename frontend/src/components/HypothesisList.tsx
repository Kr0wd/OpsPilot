import { useState } from "react";
import type { Evidence, RootCause } from "../types";
import { Badge, Empty, humanize, pct } from "../ui";

interface Props {
  causes: RootCause[];
  evidence: Evidence[];
  onShowEvidence: (ids: string[]) => void;
}

export function HypothesisList({ causes, evidence, onShowEvidence }: Props) {
  if (causes.length === 0) {
    return <Empty title="No hypotheses">The investigation found no evidence-backed explanation.</Empty>;
  }
  const byId = new Map(evidence.map((e) => [e.id, e]));
  return (
    <ol className="stack">
      {causes.map((c) => (
        <Hypothesis key={c.id} cause={c} byId={byId} onShowEvidence={onShowEvidence} />
      ))}
    </ol>
  );
}

function Hypothesis({
  cause,
  byId,
  onShowEvidence,
}: {
  cause: RootCause;
  byId: Map<string, Evidence>;
  onShowEvidence: Props["onShowEvidence"];
}) {
  const [open, setOpen] = useState(false);
  const value = pct(cause.confidence);
  const likely = cause.confidence >= 0.6;
  const cited = cause.evidence_ids.map((id) => byId.get(id)).filter((e): e is Evidence => !!e);
  return (
    <li className="card">
      <div className="hyp-head">
        <div>
          <Badge tone={likely ? "good" : "muted"}>{likely ? "Likely root cause" : "Possible cause"}</Badge>
          <h4>{cause.description}</h4>
          <p className="muted small">
            {cause.service && (
              <>
                Service <code>{cause.service}</code>
              </>
            )}
            {cause.category && <> · {humanize(cause.category)}</>}
          </p>
        </div>
        <div className="confidence">
          <span className="num">{value}%</span>
          <div className="meter" role="meter" aria-label="Confidence" aria-valuemin={0} aria-valuemax={100} aria-valuenow={value}>
            <span style={{ width: `${value}%` }} />
          </div>
        </div>
      </div>
      {cause.rationale && <p className="muted">{cause.rationale}</p>}
      <button className="link" aria-expanded={open} onClick={() => setOpen(!open)}>
        {cited.length} supporting evidence {open ? "▴" : "▾"}
      </button>
      {open && (
        <ul className="evidence-refs">
          {cited.map((e) => (
            <li key={e.id}>
              <Badge tone={`kind-${e.kind}`}>{humanize(e.kind)}</Badge>
              <span>{e.summary}</span>
              <button className="link" onClick={() => onShowEvidence([e.id])}>
                Show
              </button>
            </li>
          ))}
        </ul>
      )}
      {cited.length > 0 && (
        <button className="link" onClick={() => onShowEvidence(cited.map((e) => e.id))}>
          Highlight all in evidence
        </button>
      )}
    </li>
  );
}
