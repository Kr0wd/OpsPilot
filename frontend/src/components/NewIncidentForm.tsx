import { useState } from "react";
import { api } from "../api";
import type { Incident, Severity } from "../types";
import { errorMessage } from "../ui";

const SEVERITIES: Severity[] = ["low", "medium", "high", "critical"];

export function NewIncidentForm({ onCreated, onCancel }: { onCreated: (i: Incident) => void; onCancel: () => void }) {
  const [title, setTitle] = useState("");
  const [service, setService] = useState("");
  const [severity, setSeverity] = useState<Severity>("high");
  const [description, setDescription] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      onCreated(await api.createIncident({ title: title.trim(), service: service.trim(), severity, description: description.trim() }));
    } catch (err) {
      setError(errorMessage(err));
      setBusy(false);
    }
  }

  return (
    <form className="panel form" onSubmit={submit} aria-label="New incident">
      <div className="form-grid">
        <label>
          Title
          <input name="title" value={title} onChange={(e) => setTitle(e.target.value)} maxLength={200} required placeholder="Checkout returning 502s" />
        </label>
        <label>
          Affected service
          <input name="service" value={service} onChange={(e) => setService(e.target.value)} maxLength={100} required placeholder="gateway" />
        </label>
        <label>
          Severity
          <select name="severity" value={severity} onChange={(e) => setSeverity(e.target.value as Severity)}>
            {SEVERITIES.map((s) => (
              <option key={s} value={s}>
                {s}
              </option>
            ))}
          </select>
        </label>
        <label className="wide">
          Description
          <textarea name="description" rows={2} value={description} onChange={(e) => setDescription(e.target.value)} />
        </label>
      </div>
      {error && (
        <p className="inline-error" role="alert">
          {error}
        </p>
      )}
      <div className="btn-row">
        <button className="btn primary" type="submit" disabled={busy || !title.trim() || !service.trim()}>
          {busy ? "Creating…" : "Create incident"}
        </button>
        <button className="btn" type="button" onClick={onCancel} disabled={busy}>
          Cancel
        </button>
      </div>
    </form>
  );
}
