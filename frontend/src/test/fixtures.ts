import type { AuditEntry, Evidence, Incident, Investigation, Proposal, Verification } from "../types";

export const incident = (over: Partial<Incident> = {}): Incident => ({
  id: "i1",
  title: "Checkout returning 502s",
  description: "Customers cannot pay",
  service: "gateway",
  severity: "high",
  status: "open",
  created_at: "2026-01-01T10:00:00Z",
  ...over,
});

export const evidence: Evidence[] = [
  {
    id: "ev-log",
    kind: "log",
    source_query: "logs service=payments",
    summary: "payments ERROR x2: could not connect to server",
    data: { service: "payments", level: "ERROR", message: "could not connect to server", count: 2, first: "2026-01-01T10:01:00Z" },
    created_at: "2026-01-01T10:02:00Z",
  },
  {
    id: "ev-metric",
    kind: "metric",
    source_query: "metrics dependency_errors_total",
    summary: "dependency_errors_total{dependency=db,service=payments} = 2",
    data: { metric: "dependency_errors_total", value: 2 },
    created_at: "2026-01-01T10:02:00Z",
  },
  {
    id: "ev-trace",
    kind: "trace",
    source_query: "traces service=gateway errors_only",
    summary: "trace abcdef12: errors in payments (db.query)",
    data: { trace_id: "abcdef1234567890", services: ["gateway", "orders", "payments"] },
    created_at: "2026-01-01T10:02:00Z",
  },
];

export const investigation = (over: Partial<Investigation> = {}): Investigation => ({
  id: "inv1",
  incident_id: "i1",
  status: "completed",
  outcome: "root_cause_identified",
  summary: "Root cause: Database unreachable from payments (confidence 0.95)",
  created_at: "2026-01-01T10:02:00Z",
  completed_at: "2026-01-01T10:02:05Z",
  evidence,
  root_causes: [
    {
      id: "rc1",
      category: "db_failure",
      service: "payments",
      description: "Database unreachable from payments",
      rationale: "supported by primary, trace, metric",
      confidence: 0.95,
      evidence_ids: ["ev-log", "ev-metric", "ev-trace"],
    },
    {
      id: "rc2",
      category: "redis_outage",
      service: "orders",
      description: "Redis outage affecting orders",
      rationale: null,
      confidence: 0.4,
      evidence_ids: ["ev-log"],
    },
  ],
  ...over,
});

export const proposal = (over: Partial<Proposal> = {}): Proposal => ({
  id: "p1",
  investigation_id: "inv1",
  root_cause_id: "rc1",
  action_type: "failover_database",
  target: "payments",
  rationale: "Database unreachable from payments (confidence 0.95). Fail the service over to a healthy database replica.",
  risk: "high",
  status: "proposed",
  evidence_ids: ["ev-log", "ev-metric"],
  decided_by: null,
  decided_at: null,
  executed_at: null,
  result: null,
  ...over,
});

export const verification = (over: Partial<Verification> = {}): Verification => ({
  id: "v1",
  status: "running",
  outcome: null,
  reason: null,
  config: { required_healthy_polls: 2 },
  baseline: { available: true, services: { payments: { requests: 4, errors: 4, error_rate: 1 } } },
  scope_services: ["payments"],
  attempts: [],
  next_step: null,
  healthy_streak: 0,
  regressed: false,
  started_at: "2026-01-01T10:06:00Z",
  deadline_at: "2026-01-01T10:08:00Z",
  next_poll_at: "2026-01-01T10:06:10Z",
  completed_at: null,
  ...over,
});

export const auditEntry = (over: Partial<AuditEntry> = {}): AuditEntry => ({
  id: "a1",
  actor: "agent",
  event: "proposal.created",
  entity_type: "action_proposal",
  entity_id: "p1",
  details: { action: "failover_database", target: "payments", risk: "high" },
  created_at: "2026-01-01T10:03:00Z",
  ...over,
});

/** The routes every incident page needs; spread and override per test. */
export const detailRoutes = (over: Record<string, unknown> = {}) => ({
  "GET /incidents/i1": incident(),
  "GET /incidents/i1/investigations": [investigation()],
  "GET /incidents/i1/audit": [auditEntry()],
  "GET /investigations/inv1/proposals": [proposal()],
  ...over,
});
