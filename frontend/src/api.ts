import type { AuditEntry, Incident, Investigation, Me, NewIncident, Proposal } from "./types";

/** The API answered with an error. `message` is the server's detail text when it sent one. */
export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

/** The API could not be reached at all (network failure, or the dev proxy found nothing listening). */
export class BackendUnavailableError extends Error {
  constructor() {
    super("Cannot reach the OpsPilot API.");
  }
}

const BASE = "/api";
const TOKEN_KEY = "opspilot.token";

// The token lives in sessionStorage: it is gone when the tab closes and is never put in a URL.
export const getToken = () => sessionStorage.getItem(TOKEN_KEY);
export const setToken = (token: string) => sessionStorage.setItem(TOKEN_KEY, token);
export const clearToken = () => sessionStorage.removeItem(TOKEN_KEY);
/** Fired when the API answers 401, so the app can return to the sign-in screen. */
export const UNAUTHORIZED_EVENT = "opspilot:unauthorized";

function detailOf(text: string, status: number): string {
  try {
    const detail = JSON.parse(text)?.detail;
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) return detail.map((d) => d.msg).join("; ");
  } catch {
    /* body was not JSON */
  }
  return `Request failed (HTTP ${status})`;
}

async function request<T>(path: string, init?: { method?: string; body?: unknown }): Promise<T> {
  let res: Response;
  try {
    res = await fetch(BASE + path, {
      method: init?.method ?? "GET",
      headers: { "Content-Type": "application/json", ...(getToken() ? { Authorization: `Bearer ${getToken()}` } : {}) },
      body: init?.body === undefined ? undefined : JSON.stringify(init.body),
    });
  } catch {
    throw new BackendUnavailableError();
  }
  const text = await res.text();
  if (res.ok) return (text ? JSON.parse(text) : undefined) as T;
  // 502/504 and an empty-bodied 500 are what a proxy returns when nothing is listening upstream.
  if (res.status === 502 || res.status === 504 || (res.status === 500 && text === "")) {
    throw new BackendUnavailableError();
  }
  const message = detailOf(text, res.status);
  // The detail travels with the event so the sign-in screen can say "expired" rather than just "not accepted".
  if (res.status === 401) window.dispatchEvent(new CustomEvent(UNAUTHORIZED_EVENT, { detail: message }));
  throw new ApiError(res.status, message);
}

export const isUnavailable = (e: unknown): e is BackendUnavailableError => e instanceof BackendUnavailableError;

export const api = {
  health: () => request<{ status: string }>("/health"),
  me: () => request<Me>("/auth/me"),
  listIncidents: () => request<Incident[]>("/incidents"),
  getIncident: (id: string) => request<Incident>(`/incidents/${id}`),
  createIncident: (body: NewIncident) => request<Incident>("/incidents", { method: "POST", body }),
  listInvestigations: (incidentId: string) => request<Investigation[]>(`/incidents/${incidentId}/investigations`),
  startInvestigation: (incidentId: string) =>
    request<Investigation>(`/incidents/${incidentId}/investigations`, { method: "POST" }),
  audit: (incidentId: string) => request<AuditEntry[]>(`/incidents/${incidentId}/audit`),
  listProposals: (investigationId: string) => request<Proposal[]>(`/investigations/${investigationId}/proposals`),
  createProposals: (investigationId: string) =>
    request<Proposal[]>(`/investigations/${investigationId}/proposals`, { method: "POST" }),
  // Who is acting is decided by the server from the bearer token; the client sends only the comment.
  decide: (id: string, verb: "approve" | "reject", comment: string) =>
    request<Proposal>(`/proposals/${id}/${verb}`, { method: "POST", body: { comment } }),
  execute: (id: string) => request<Proposal>(`/proposals/${id}/execute`, { method: "POST" }),
  // Runs the next verification attempt if one is due (the server owns the schedule).
  pollVerification: (id: string) => request<Proposal>(`/proposals/${id}/verification/poll`, { method: "POST" }),
};
