import { useEffect, useState } from "react";
import { api } from "../api";
import { useUser } from "../hooks";
import type { Verification } from "../types";
import { Badge, errorMessage, formatTime, humanize } from "../ui";

const POLL_MS = 5000; // the server decides whether an attempt is due; asking more often does nothing extra

const OUTCOME: Record<string, { label: string; tone: string }> = {
  recovered: { label: "Recovered", tone: "good" },
  partially_recovered: { label: "Partially recovered", tone: "warn" },
  unresolved: { label: "Unresolved", tone: "bad" },
  inconclusive: { label: "Inconclusive", tone: "warn" },
};

type Stats = { requests?: number; errors?: number; error_rate?: number | null; verdict?: string; unavailable?: string };

const pct = (r: number | null | undefined) => (r == null ? "n/a" : `${Math.round(r * 100)}%`);

/** Independent post-action health check: baseline before the action, then each attempt's findings and the outcome.
 *  Nothing here comes from the executor's own success message. */
export function VerificationPanel({ proposalId, v, onChanged }: { proposalId: string; v: Verification; onChanged: () => void }) {
  const canPoll = ["operator", "approver"].includes(useUser()?.role ?? "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const running = v.status === "running";

  async function check() {
    setBusy(true);
    setError(null);
    try {
      await api.pollVerification(proposalId);
      onChanged();
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  useEffect(() => {
    if (!running || !canPoll) return;
    const t = setInterval(() => {
      api.pollVerification(proposalId).then(onChanged, () => undefined);
    }, POLL_MS);
    return () => clearInterval(t);
  }, [running, canPoll, proposalId, onChanged]);

  const last = v.attempts[v.attempts.length - 1];
  const outcome = v.outcome ? OUTCOME[v.outcome] : null;
  const base = v.baseline.services as Record<string, Stats> | undefined;
  return (
    <section className="verification" aria-label="Post-action verification" data-testid="verification">
      <div className="card-head">
        <h5>Post-action verification</h5>
        {outcome ? <Badge tone={outcome.tone}>{outcome.label}</Badge> : <Badge tone="warn">Verifying…</Badge>}
      </div>
      {running && (
        <p className="small muted">
          {v.attempts.length} attempt(s) · next check {formatTime(v.next_poll_at)} · deadline {formatTime(v.deadline_at)} · needs{" "}
          {String(v.config.required_healthy_polls)} consecutive healthy checks
        </p>
      )}
      {v.baseline.available === false && <p className="small muted">No pre-action baseline: {String(v.baseline.reason ?? "unavailable")}</p>}
      <table className="small">
        <thead>
          <tr>
            <th>Service</th>
            <th>Before</th>
            <th>Latest check</th>
          </tr>
        </thead>
        <tbody>
          {v.scope_services.map((s) => {
            const b = base?.[s];
            const l = last?.services[s] as Stats | undefined;
            return (
              <tr key={s}>
                <td>
                  <code>{s}</code>
                </td>
                <td>{b && b.requests != null ? `${pct(b.error_rate)} of ${b.requests} failed` : "n/a"}</td>
                <td>
                  {l ? (
                    <>
                      <Badge tone={l.verdict === "healthy" ? "good" : l.verdict === "failing" ? "bad" : "warn"}>{humanize(l.verdict ?? "")}</Badge>{" "}
                      {l.unavailable ? l.unavailable : `${pct(l.error_rate)} of ${l.requests ?? 0} failed`}
                    </>
                  ) : (
                    "waiting"
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
      {v.attempts.length > 0 && (
        <details>
          <summary className="small muted">Attempts ({v.attempts.length})</summary>
          <ol className="small">
            {v.attempts.map((a) => (
              <li key={a.n}>
                {formatTime(a.at)} · {humanize(a.verdict)} · healthy streak {a.streak}
              </li>
            ))}
          </ol>
        </details>
      )}
      {v.reason && (
        <p className={v.outcome === "recovered" ? "" : "inline-error"} data-testid="verification-reason">
          {v.reason}
        </p>
      )}
      {v.next_step && (
        <p className="small" data-testid="verification-next-step">
          <strong>Next step:</strong> {v.next_step.text}
        </p>
      )}
      {running && canPoll && (
        <button className="btn" disabled={busy} onClick={check}>
          Check now
        </button>
      )}
      {error && (
        <p className="inline-error" role="alert">
          {error}
        </p>
      )}
    </section>
  );
}
