import { useEffect, useState } from "react";
import { api } from "../api";
import { AuditTimeline } from "../components/AuditTimeline";
import { EvidencePanel, type Focus } from "../components/EvidencePanel";
import { HypothesisList } from "../components/HypothesisList";
import { ProposalList } from "../components/ProposalList";
import { useAsync, useCan } from "../hooks";
import type { Investigation, Proposal } from "../types";
import { Badge, Empty, ErrorState, Loading, Section, SeverityBadge, StatusBadge, errorMessage, formatTime } from "../ui";

export function IncidentDetail({ id }: { id: string }) {
  const incident = useAsync(() => api.getIncident(id), [id]);
  const canOperate = useCan("operator");
  const investigations = useAsync(() => api.listInvestigations(id), [id]);
  const audit = useAsync(() => api.audit(id), [id]);
  const [selected, setSelected] = useState(0);
  const [running, setRunning] = useState(false);
  const [runError, setRunError] = useState<string | null>(null);
  const [focus, setFocus] = useState<Focus | null>(null);

  const unfinished = investigations.data?.some((i) => i.status === "pending" || i.status === "running") ?? false;
  const reloadInvestigations = investigations.reload;
  useEffect(() => {
    // A queued or running investigation finishes on the worker: keep refreshing until it does.
    if (!unfinished) return;
    const t = setInterval(() => {
      reloadInvestigations();
      incident.reload();
      audit.reload();
    }, 2000);
    return () => clearInterval(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [unfinished, reloadInvestigations]);

  const inv: Investigation | undefined = investigations.data?.[selected];
  const proposals = useAsync(() => (inv ? api.listProposals(inv.id) : Promise.resolve([] as Proposal[])), [inv?.id]);
  const [generating, setGenerating] = useState(false);
  const [genError, setGenError] = useState<string | null>(null);

  const showEvidence = (ids: string[]) => setFocus({ ids: new Set(ids), nonce: Date.now() });
  const refreshAfterAction = () => {
    proposals.reload();
    audit.reload();
  };

  async function runInvestigation() {
    setRunning(true);
    setRunError(null);
    try {
      await api.startInvestigation(id);
      setSelected(0);
      setFocus(null);
      investigations.reload();
      incident.reload();
      audit.reload();
    } catch (e) {
      setRunError(errorMessage(e));
    } finally {
      setRunning(false);
    }
  }

  async function generate() {
    if (!inv) return;
    setGenerating(true);
    setGenError(null);
    try {
      await api.createProposals(inv.id);
      refreshAfterAction();
    } catch (e) {
      setGenError(errorMessage(e));
    } finally {
      setGenerating(false);
    }
  }

  if (incident.loading && !incident.data) return <Loading label="Loading incident…" />;
  if (incident.error && !incident.data) return <ErrorState error={incident.error} onRetry={incident.reload} />;
  const i = incident.data!;

  return (
    <>
      <a className="back" href="#/">
        ← All incidents
      </a>
      <header className="incident-head">
        <div>
          <h2>{i.title}</h2>
          <p className="muted">
            Affected service <code>{i.service}</code> · opened {formatTime(i.created_at)}
          </p>
          {i.description && <p>{i.description}</p>}
        </div>
        <div className="badges">
          <SeverityBadge value={i.severity} />
          <StatusBadge value={i.status} />
        </div>
      </header>

      <div className="detail-grid">
        <Section
          className="area-summary"
          title="Investigation"
          aside={
            <button
              className="btn primary"
              onClick={runInvestigation}
              disabled={running || !canOperate}
              title={canOperate ? undefined : "Running investigations needs the operator role"}
            >
              {running ? "Investigating…" : inv ? "Re-run investigation" : "Run investigation"}
            </button>
          }
        >
          {runError && (
            <p className="inline-error" role="alert">
              {runError}
            </p>
          )}
          {running && <Loading label="Querying logs, metrics and traces…" />}
          {investigations.loading && !investigations.data ? (
            <Loading label="Loading investigations…" />
          ) : investigations.error && !investigations.data ? (
            <ErrorState error={investigations.error} onRetry={investigations.reload} />
          ) : !inv ? (
            !running && <Empty title="No investigation yet">Run one to collect evidence and find the likely root cause.</Empty>
          ) : (
            <InvestigationSummary
              inv={inv}
              all={investigations.data!}
              selected={selected}
              onSelect={(n) => {
                setSelected(n);
                setFocus(null);
              }}
            />
          )}
        </Section>

        {inv && (
          <>
            <Section className="area-hyp" title="Root-cause hypotheses">
              <HypothesisList causes={inv.root_causes} evidence={inv.evidence} onShowEvidence={showEvidence} />
            </Section>

            <Section className="area-rec" title="Recovery proposals">
              {inv.outcome !== "root_cause_identified" ? (
                <Empty title="No recovery actions proposed">Actions are only proposed once a root cause is identified.</Empty>
              ) : proposals.loading && !proposals.data ? (
                <Loading label="Loading proposals…" />
              ) : proposals.error && !proposals.data ? (
                <ErrorState error={proposals.error} onRetry={proposals.reload} />
              ) : proposals.data!.length === 0 ? (
                <Empty title="No proposals yet">
                  <button className="btn" onClick={generate} disabled={generating || !canOperate}>
                    {generating ? "Generating…" : "Generate recovery proposals"}
                  </button>
                  {genError && (
                    <p className="inline-error" role="alert">
                      {genError}
                    </p>
                  )}
                </Empty>
              ) : (
                <ProposalList proposals={proposals.data!} onChanged={refreshAfterAction} onShowEvidence={showEvidence} />
              )}
            </Section>

            <Section className="area-evi" title="Evidence">
              <EvidencePanel key={inv.id} evidence={inv.evidence} focus={focus} />
            </Section>
          </>
        )}

        <Section className="area-audit" title="Audit history">
          {audit.loading && !audit.data ? (
            <Loading label="Loading history…" />
          ) : audit.error && !audit.data ? (
            <ErrorState error={audit.error} onRetry={audit.reload} />
          ) : (
            <AuditTimeline entries={audit.data!} />
          )}
        </Section>
      </div>
    </>
  );
}

function InvestigationSummary({
  inv,
  all,
  selected,
  onSelect,
}: {
  inv: Investigation;
  all: Investigation[];
  selected: number;
  onSelect: (n: number) => void;
}) {
  const unfinished = inv.status === "pending" || inv.status === "running";
  const tone = inv.status === "failed" ? "bad" : inv.outcome === "root_cause_identified" ? "good" : "warn";
  const label = unfinished
    ? inv.status === "pending" ? "Investigation queued…" : "Investigation running…"
    : inv.status === "failed" ? "Investigation failed" : inv.outcome === "root_cause_identified" ? "Root cause identified" : "Insufficient evidence";
  return (
    <div>
      <div className="summary-head">
        <Badge tone={tone}>{label}</Badge>
        <span className="muted small">
          Started {formatTime(inv.created_at)} · {inv.evidence.length} evidence items
        </span>
        {all.length > 1 && (
          <select name="investigation" aria-label="Select investigation" value={selected} onChange={(e) => onSelect(Number(e.target.value))}>
            {all.map((x, n) => (
              <option key={x.id} value={n}>
                Run {all.length - n} · {formatTime(x.created_at)}
              </option>
            ))}
          </select>
        )}
      </div>
      {inv.summary && <p className={inv.status === "failed" ? "inline-error" : ""}>{inv.summary}</p>}
      {!!inv.gaps?.length && (
        <details className="gaps" open>
          <summary>Evidence gaps ({inv.gaps.length})</summary>
          <ul>
            {inv.gaps.map((g) => (
              <li key={g}>{g}</li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}
