import { useState } from "react";
import { api } from "../api";
import { useUser } from "../hooks";
import { VerificationPanel } from "./VerificationPanel";
import type { Proposal } from "../types";
import { Empty, SeverityBadge, StatusBadge, errorMessage, formatTime, humanize } from "../ui";

interface Props {
  proposals: Proposal[];
  onChanged: () => void;
  onShowEvidence: (ids: string[]) => void;
}

export function ProposalList({ proposals, onChanged, onShowEvidence }: Props) {
  if (proposals.length === 0) return <Empty title="No proposals" />;
  return (
    <ul className="stack">
      {proposals.map((p) => (
        <ProposalCard key={p.id} p={p} onChanged={onChanged} onShowEvidence={onShowEvidence} />
      ))}
    </ul>
  );
}

function ProposalCard({ p, onChanged, onShowEvidence }: { p: Proposal } & Omit<Props, "proposals">) {
  // The server enforces roles too; the UI just does not offer what would be refused.
  const isApprover = useUser()?.role === "approver";
  const [comment, setComment] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [confirming, setConfirming] = useState(false);

  const highRisk = p.risk === "high" || p.risk === "critical";
  const needsComment = highRisk && !comment.trim();

  async function run(fn: () => Promise<unknown>) {
    setBusy(true);
    setError(null);
    try {
      await fn();
      setComment("");
      onChanged();
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
      setConfirming(false);
    }
  }

  return (
    <li className="card">
      <div className="card-head">
        <h4>{humanize(p.action_type)}</h4>
        <div className="badges">
          <SeverityBadge value={p.risk} />
          <StatusBadge value={p.status} />
        </div>
      </div>
      <p className="muted small">
        Target <code>{p.target}</code> · risk <strong>{p.risk}</strong>
      </p>
      <p>{p.rationale}</p>
      {p.evidence_ids.length > 0 && (
        <button className="link" onClick={() => onShowEvidence(p.evidence_ids)}>
          {p.evidence_ids.length} supporting evidence — highlight
        </button>
      )}

      {p.status === "proposed" && !isApprover && <p className="small muted">Approving or rejecting needs the approver role.</p>}
      {p.status === "proposed" && isApprover && (
        <div className="decision">
          <label>
            Comment {highRisk && <span className="req">(required for high-risk actions)</span>}
            <textarea name="comment" rows={2} value={comment} onChange={(e) => setComment(e.target.value)} placeholder="Why is this safe to run?" />
          </label>
          <div className="btn-row">
            <button className="btn primary" disabled={busy || needsComment} onClick={() => run(() => api.decide(p.id, "approve", comment.trim()))}>
              Approve
            </button>
            <button className="btn" disabled={busy} onClick={() => run(() => api.decide(p.id, "reject", comment.trim()))}>
              Reject
            </button>
          </div>
          {needsComment && <p className="hint small">Add a comment to approve a high-risk action.</p>}
        </div>
      )}

      {p.status === "approved" && (
        <div className="decision">
          <p className="small">
            Approved by <strong>{p.decided_by}</strong> · {formatTime(p.decided_at)}. Not executed yet.
          </p>
          {confirming ? (
            <div className="confirm" role="alertdialog" aria-label="Confirm execution">
              <p>
                Run <strong>{humanize(p.action_type).toLowerCase()}</strong> on <code>{p.target}</code> now?
              </p>
              <div className="btn-row">
                <button className="btn danger" disabled={busy} onClick={() => run(() => api.execute(p.id))}>
                  Confirm execute
                </button>
                <button className="btn" disabled={busy} onClick={() => setConfirming(false)}>
                  Cancel
                </button>
              </div>
            </div>
          ) : (
            isApprover ? (
              <button className="btn primary" onClick={() => setConfirming(true)}>
                Execute action…
              </button>
            ) : (
              <p className="small muted">Executing needs the approver role.</p>
            )
          )}
        </div>
      )}

      {p.status === "rejected" && (
        <p className="small muted">
          Rejected by <strong>{p.decided_by}</strong> · {formatTime(p.decided_at)}
        </p>
      )}
      {p.status === "executing" && <p className="small muted">Execution in progress…</p>}
      {(p.status === "executed" || p.status === "failed") && (
        <div className={`result ${p.status}`}>
          <p className="small muted">
            {p.status === "executed" ? "Execution result" : "Execution failed"} · {formatTime(p.executed_at)}
          </p>
          <p>{p.result}</p>
          {p.verification && <VerificationPanel proposalId={p.id} v={p.verification} onChanged={onChanged} />}
        </div>
      )}
      {error && (
        <p className="inline-error" role="alert">
          {error}
        </p>
      )}
    </li>
  );
}
