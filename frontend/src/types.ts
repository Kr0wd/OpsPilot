// Mirrors the FastAPI response models.

export type Role = "viewer" | "operator" | "approver";
export type Severity = "low" | "medium" | "high" | "critical";
export type IncidentStatus = "open" | "investigating" | "resolved";
export type EvidenceKind = "metric" | "log" | "trace";
export type Outcome = "root_cause_identified" | "insufficient_evidence";
export type InvestigationStatus = "pending" | "running" | "completed" | "failed";
export type ActionStatus = "proposed" | "approved" | "rejected" | "executing" | "executed" | "failed";

export interface Me {
  name: string;
  role: Role;
}

export interface Incident {
  id: string;
  title: string;
  description: string;
  service: string;
  severity: Severity;
  status: IncidentStatus;
  telemetry_ref?: string | null;
  created_at: string;
}

export interface NewIncident {
  title: string;
  description: string;
  service: string;
  severity: Severity;
}

export interface Evidence {
  id: string;
  kind: EvidenceKind;
  source_query: string;
  summary: string;
  data: Record<string, unknown>;
  created_at: string;
}

export interface RootCause {
  id: string;
  category: string | null;
  service: string | null;
  description: string;
  rationale: string | null;
  confidence: number;
  evidence_ids: string[];
}

export interface Investigation {
  id: string;
  incident_id: string;
  status: InvestigationStatus;
  outcome: Outcome | null;
  summary: string | null;
  gaps?: string[]; // what the evidence could not cover: truncation, exclusions, missing or conflicting telemetry
  created_at: string;
  completed_at: string | null;
  root_causes: RootCause[];
  evidence: Evidence[];
}

export type VerificationOutcome = "recovered" | "partially_recovered" | "unresolved" | "inconclusive";

export interface VerificationAttempt {
  n: number;
  at: string;
  verdict: string;
  streak: number;
  services: Record<string, { verdict?: string; requests?: number; errors?: number; error_rate?: number | null; unavailable?: string }>;
}

// Independent post-action health check (server-side, from incident-scoped telemetry; not the executor's response).
export interface Verification {
  id: string;
  status: "running" | "completed";
  outcome: VerificationOutcome | null;
  reason: string | null;
  config: Record<string, unknown>;
  baseline: Record<string, unknown>;
  scope_services: string[];
  attempts: VerificationAttempt[];
  next_step: { kind: string; text: string; proposal_id?: string } | null;
  healthy_streak: number;
  regressed: boolean;
  started_at: string;
  deadline_at: string;
  next_poll_at: string;
  completed_at: string | null;
}

export interface Proposal {
  id: string;
  investigation_id: string;
  root_cause_id: string | null;
  action_type: string;
  target: string;
  rationale: string;
  risk: Severity;
  status: ActionStatus;
  evidence_ids: string[];
  decided_by: string | null;
  decided_at: string | null;
  executed_at: string | null;
  result: string | null;
  verification?: Verification | null;
}

export interface AuditEntry {
  id: string;
  actor: string;
  event: string;
  entity_type: string;
  entity_id: string;
  details: Record<string, unknown>;
  created_at: string;
}
