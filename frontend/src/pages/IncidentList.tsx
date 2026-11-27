import { useMemo, useState } from "react";
import { api } from "../api";
import { NewIncidentForm } from "../components/NewIncidentForm";
import { useAsync, useCan } from "../hooks";
import type { Incident, IncidentStatus, Severity } from "../types";
import { Empty, ErrorState, Loading, SeverityBadge, StatusBadge, formatTime } from "../ui";

const STATUSES: IncidentStatus[] = ["open", "investigating", "resolved"];
const SEVERITIES: Severity[] = ["critical", "high", "medium", "low"];

export function IncidentList() {
  const incidents = useAsync(api.listIncidents, []);
  const canCreate = useCan("operator");
  const [creating, setCreating] = useState(false);
  const [query, setQuery] = useState("");
  const [status, setStatus] = useState("");
  const [severity, setSeverity] = useState("");

  const all = incidents.data ?? [];
  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    return all.filter(
      (i) =>
        (!status || i.status === status) &&
        (!severity || i.severity === severity) &&
        (!q || i.title.toLowerCase().includes(q) || i.service.toLowerCase().includes(q)),
    );
  }, [all, query, status, severity]);

  return (
    <>
      <div className="page-head">
        <div>
          <h2>Incidents</h2>
          {incidents.data && (
            <p className="muted">{STATUSES.map((s) => `${all.filter((i) => i.status === s).length} ${s}`).join(" · ")}</p>
          )}
        </div>
        <button
          className="btn primary"
          onClick={() => setCreating(true)}
          disabled={creating || !canCreate}
          title={canCreate ? undefined : "Creating incidents needs the operator role"}
        >
          New incident
        </button>
      </div>

      {creating && (
        <NewIncidentForm
          onCancel={() => setCreating(false)}
          onCreated={(i) => {
            setCreating(false);
            window.location.hash = `#/incidents/${i.id}`;
          }}
        />
      )}

      <div className="filters">
        <input
          type="search"
          name="search"
          aria-label="Search incidents"
          placeholder="Search title or service"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />
        <select name="status" aria-label="Filter by status" value={status} onChange={(e) => setStatus(e.target.value)}>
          <option value="">All statuses</option>
          {STATUSES.map((s) => (
            <option key={s} value={s}>
              {s}
            </option>
          ))}
        </select>
        <select name="severity" aria-label="Filter by severity" value={severity} onChange={(e) => setSeverity(e.target.value)}>
          <option value="">All severities</option>
          {SEVERITIES.map((s) => (
            <option key={s} value={s}>
              {s}
            </option>
          ))}
        </select>
      </div>

      {incidents.loading && !incidents.data ? (
        <Loading label="Loading incidents…" />
      ) : incidents.error && !incidents.data ? (
        <ErrorState error={incidents.error} onRetry={incidents.reload} />
      ) : all.length === 0 ? (
        <Empty title="No incidents yet">Create one to start an investigation.</Empty>
      ) : shown.length === 0 ? (
        <Empty title="No incidents match these filters" />
      ) : (
        <IncidentTable incidents={shown} />
      )}
    </>
  );
}

function IncidentTable({ incidents }: { incidents: Incident[] }) {
  return (
    <table className="incidents">
      <thead>
        <tr>
          <th>Severity</th>
          <th>Incident</th>
          <th>Service</th>
          <th>Status</th>
          <th>Opened</th>
        </tr>
      </thead>
      <tbody>
        {incidents.map((i) => (
          <tr key={i.id}>
            <td data-label="Severity">
              <SeverityBadge value={i.severity} />
            </td>
            <td data-label="Incident">
              <a href={`#/incidents/${i.id}`}>{i.title}</a>
            </td>
            <td data-label="Service">
              <code>{i.service}</code>
            </td>
            <td data-label="Status">
              <StatusBadge value={i.status} />
            </td>
            <td data-label="Opened" className="muted">
              {formatTime(i.created_at)}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
