import type { ReactNode } from "react";
import { ApiError, isUnavailable } from "./api";

export const humanize = (s: string) => {
  const t = s.replace(/[_.]/g, " ");
  return t.charAt(0).toUpperCase() + t.slice(1);
};

export const pct = (confidence: number) => Math.round(confidence * 100);

export function formatTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  return Number.isNaN(d.getTime())
    ? "—"
    : d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

/** A coloured label. The text always carries the meaning; colour only reinforces it. */
export function Badge({ tone, children }: { tone: string; children: ReactNode }) {
  return <span className={`badge tone-${tone}`}>{children}</span>;
}

export const SeverityBadge = ({ value }: { value: string }) => <Badge tone={`sev-${value}`}>{humanize(value)}</Badge>;
export const StatusBadge = ({ value }: { value: string }) => <Badge tone={`status-${value}`}>{humanize(value)}</Badge>;

export function Loading({ label = "Loading…" }: { label?: string }) {
  return (
    <div className="state" role="status">
      <span className="spinner" aria-hidden="true" />
      {label}
    </div>
  );
}

export function Empty({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <div className="state empty">
      <strong>{title}</strong>
      {children && <div className="muted">{children}</div>}
    </div>
  );
}

export function errorMessage(error: unknown): string {
  if (isUnavailable(error)) return "Cannot reach the OpsPilot API. Check that the backend is running.";
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : "Something went wrong.";
}

export function ErrorState({ error, onRetry }: { error: unknown; onRetry?: () => void }) {
  return (
    <div className="state error" role="alert">
      <strong>{isUnavailable(error) ? "API unreachable" : "Could not load this"}</strong>
      <div className="muted">{errorMessage(error)}</div>
      {onRetry && (
        <button className="btn" onClick={onRetry}>
          Retry
        </button>
      )}
    </div>
  );
}

export function Section({ title, aside, children, className = "" }: { title: string; aside?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <section className={`panel ${className}`}>
      <header className="panel-head">
        <h3>{title}</h3>
        {aside}
      </header>
      {children}
    </section>
  );
}
