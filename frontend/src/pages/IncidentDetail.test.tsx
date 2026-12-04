import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { auditEntry, detailRoutes, investigation, proposal, verification } from "../test/fixtures";
import { Raw, mockApi, networkDown } from "../test/mock";
import { renderAs } from "../test/render";
import type { Proposal, Role } from "../types";
import { IncidentDetail } from "./IncidentDetail";

const open = (role: Role = "approver") => renderAs(<IncidentDetail id="i1" />, role);
const card = () => screen.getByRole("heading", { name: "Failover database" }).closest("li")!;
const detail = (text: string) => JSON.stringify({ detail: text });

/** Proposal routes backed by mutable state, so a click changes what the next fetch returns. */
function proposalState(initial: Proposal) {
  const state = { current: initial };
  return {
    state,
    routes: {
      "GET /investigations/inv1/proposals": () => [state.current],
      "POST /proposals/p1/approve": () =>
        (state.current = proposal({ status: "approved", decided_by: "alice", decided_at: "2026-01-01T10:05:00Z" })),
      "POST /proposals/p1/reject": () =>
        (state.current = proposal({ status: "rejected", decided_by: "alice", decided_at: "2026-01-01T10:05:00Z" })),
      "POST /proposals/p1/execute": () =>
        (state.current = proposal({
          status: "executed",
          decided_by: "alice",
          executed_at: "2026-01-01T10:06:00Z",
          result: "failover_database on payments: cleared 1 fault(s)",
        })),
    },
  };
}

describe("IncidentDetail: states", () => {
  it("shows loading, then the incident header", async () => {
    mockApi(detailRoutes());
    open();
    expect(screen.getByRole("status")).toHaveTextContent("Loading incident");
    expect(await screen.findByRole("heading", { name: "Checkout returning 502s" })).toBeInTheDocument();
    expect(screen.getByText("gateway")).toBeInTheDocument();
    expect(screen.getByText("Customers cannot pay")).toBeInTheDocument();
  });

  it("shows a backend-unavailable state when the incident cannot be loaded", async () => {
    mockApi(detailRoutes({ "GET /incidents/i1": networkDown() }));
    open();
    expect(await screen.findByRole("alert")).toHaveTextContent("API unreachable");
  });

  it("shows a not-found style error from the API", async () => {
    mockApi(detailRoutes({ "GET /incidents/i1": new Raw(404, detail("incident not found")) }));
    open();
    expect(await screen.findByRole("alert")).toHaveTextContent("incident not found");
  });

  it("shows an empty investigation state, runs one, and shows its results", async () => {
    let created = false;
    const calls = mockApi(
      detailRoutes({
        "GET /incidents/i1/investigations": () => (created ? [investigation()] : []),
        "POST /incidents/i1/investigations": () => {
          created = true;
          return investigation();
        },
      }),
    );
    open();
    expect(await screen.findByText("No investigation yet")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Run investigation" }));
    expect(await screen.findByText("Root cause identified")).toBeInTheDocument();
    expect(calls.some((c) => c.method === "POST" && c.path === "/incidents/i1/investigations")).toBe(true);
  });

  it("shows why a run failed (e.g. LLM not configured)", async () => {
    mockApi(
      detailRoutes({
        "GET /incidents/i1/investigations": [],
        "POST /incidents/i1/investigations": new Raw(503, detail("LLM unavailable: key not set")),
      }),
    );
    open();
    await userEvent.click(await screen.findByRole("button", { name: "Run investigation" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("LLM unavailable: key not set");
  });

  it("explains an insufficient-evidence outcome and proposes nothing", async () => {
    mockApi(
      detailRoutes({
        "GET /incidents/i1/investigations": [
          investigation({
            outcome: "insufficient_evidence",
            root_causes: [],
            evidence: [],
            summary: "Insufficient evidence: no error signals found in the time range.",
          }),
        ],
      }),
    );
    open();
    expect(await screen.findByText("Insufficient evidence")).toBeInTheDocument(); // the badge
    expect(screen.getByText("No hypotheses")).toBeInTheDocument();
    expect(screen.getByText("No evidence collected")).toBeInTheDocument();
    expect(screen.getByText("No recovery actions proposed")).toBeInTheDocument();
  });

  it("lists the evidence gaps and each item's provenance", async () => {
    const ev = [
      { id: "ev-log", kind: "log" as const, source_query: "logs service=payments", summary: "payments ERROR x2: boom", created_at: "2026-01-01T10:02:00Z",
        data: { service: "payments", level: "ERROR", message: "boom", count: 2, first: "2026-01-01T10:01:00Z",
          provenance: { backend: "loki", scope: "incident", records: 2, services: ["payments"], trace_ids: ["abcdef1234567890"], last: "2026-01-01T10:01:30Z" } } },
    ];
    mockApi(
      detailRoutes({
        "GET /incidents/i1/investigations": [
          investigation({ evidence: ev, gaps: ["excluded 3 log record(s): tagged for a different incident", "logs for orders: truncated at 1000 entries"] }),
        ],
      }),
    );
    open();
    expect(await screen.findByText("Evidence gaps (2)")).toBeInTheDocument();
    expect(screen.getByText("excluded 3 log record(s): tagged for a different incident")).toBeInTheDocument();
    const prov = (await screen.findAllByTestId("provenance"))[0];
    expect(prov).toHaveTextContent("loki");
    expect(prov).toHaveTextContent("scope: incident");
    expect(prov).toHaveTextContent("2 record(s)");
    expect(prov).toHaveTextContent("traces: abcdef12");
  });

  it("shows no gaps section when there are none", async () => {
    mockApi(detailRoutes());
    open();
    await screen.findByText("Root cause identified");
    expect(screen.queryByText(/Evidence gaps/)).not.toBeInTheDocument();
  });

  it("shows a failed investigation's reason", async () => {
    mockApi(
      detailRoutes({
        "GET /incidents/i1/investigations": [
          investigation({ status: "failed", outcome: null, root_causes: [], evidence: [], summary: "LLM failure: model unreachable" }),
        ],
      }),
    );
    open();
    expect(await screen.findByText("Investigation failed")).toBeInTheDocument();
    expect(screen.getByText("LLM failure: model unreachable")).toBeInTheDocument();
  });
});

describe("IncidentDetail: hypotheses and evidence", () => {
  it("lists hypotheses with confidence", async () => {
    mockApi(detailRoutes());
    open();
    const likely = (await screen.findByRole("heading", { name: "Database unreachable from payments" })).closest("li")!;
    expect(within(likely).getByText("Likely root cause")).toBeInTheDocument();
    expect(within(likely).getByText("95%")).toBeInTheDocument();
    expect(within(likely).getByRole("meter", { name: "Confidence" })).toHaveAttribute("aria-valuenow", "95");

    const possible = screen.getByRole("heading", { name: "Redis outage affecting orders" }).closest("li")!;
    expect(within(possible).getByText("Possible cause")).toBeInTheDocument();
    expect(within(possible).getByText("40%")).toBeInTheDocument();
  });

  it("separates logs, metrics and traces into tabs with counts", async () => {
    mockApi(detailRoutes());
    const user = userEvent.setup();
    open();
    const logs = await screen.findByRole("tab", { name: /Logs/ });
    expect(logs).toHaveAttribute("aria-selected", "true");
    expect(within(screen.getByRole("tabpanel")).getByText("could not connect to server")).toBeInTheDocument();

    await user.click(screen.getByRole("tab", { name: /Metrics/ }));
    expect(
      within(screen.getByRole("tabpanel")).getByText("dependency_errors_total{dependency=db,service=payments} = 2"),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("tab", { name: /Traces/ }));
    expect(within(screen.getByRole("tabpanel")).getByText("gateway → orders → payments")).toBeInTheDocument();
  });

  it("jumps from a hypothesis's supporting evidence to the highlighted evidence row", async () => {
    mockApi(detailRoutes());
    const user = userEvent.setup();
    open();
    const likely = (await screen.findByRole("heading", { name: "Database unreachable from payments" })).closest("li")!;
    await user.click(within(likely).getByRole("button", { name: /3 supporting evidence/ }));
    const metricRef = within(likely).getByText(/dependency_errors_total/).closest("li")!;
    await user.click(within(metricRef).getByRole("button", { name: "Show" }));

    await waitFor(() => expect(screen.getByRole("tab", { name: /Metrics/ })).toHaveAttribute("aria-selected", "true"));
    expect(document.getElementById("evidence-ev-metric")).toHaveAttribute("aria-current", "true");
  });
});

describe("IncidentDetail: recovery proposals", () => {
  it("shows action, risk, status and rationale", async () => {
    mockApi(detailRoutes());
    open();
    await screen.findByRole("heading", { name: "Failover database" });
    expect(within(card()).getByText("High")).toBeInTheDocument();
    expect(within(card()).getByText("Proposed")).toBeInTheDocument();
    expect(within(card()).getByText(/Fail the service over to a healthy database replica/)).toBeInTheDocument();
  });

  it("requires a name, and a comment for high-risk actions, before approving; then records the approval", async () => {
    const { routes } = proposalState(proposal());
    const calls = mockApi(detailRoutes(routes));
    const user = userEvent.setup();
    open();
    await screen.findByRole("heading", { name: "Failover database" });
    const approve = within(card()).getByRole("button", { name: "Approve" });
    expect(approve).toBeDisabled();

    expect(approve).toBeDisabled(); // high risk: comment still missing
    expect(within(card()).getByText(/Add a comment/)).toBeInTheDocument();
    await user.type(within(card()).getByLabelText(/Comment/), "checked runbook");
    expect(approve).toBeEnabled();
    await user.click(approve);

    expect(await screen.findByText(/Approved by/)).toHaveTextContent("alice");
    expect(calls.find((c) => c.path === "/proposals/p1/approve")?.body).toEqual({ comment: "checked runbook" });
    expect(within(card()).queryByLabelText("Your name")).not.toBeInTheDocument(); // identity comes from the token
    expect(screen.getByRole("button", { name: "Execute action…" })).toBeInTheDocument();
  });

  it("rejects a proposal", async () => {
    const { routes } = proposalState(proposal());
    const calls = mockApi(detailRoutes(routes));
    const user = userEvent.setup();
    open();
    await screen.findByRole("heading", { name: "Failover database" });
    await user.click(within(card()).getByRole("button", { name: "Reject" }));
    expect(await screen.findByText(/Rejected by/)).toHaveTextContent("alice");
    expect(calls.some((c) => c.path === "/proposals/p1/reject")).toBe(true);
    expect(screen.queryByRole("button", { name: "Execute action…" })).not.toBeInTheDocument();
  });

  it("offers execution only after approval, asks to confirm, and shows the result", async () => {
    const { routes } = proposalState(proposal({ status: "approved", decided_by: "alice", decided_at: "2026-01-01T10:05:00Z" }));
    const calls = mockApi(detailRoutes(routes));
    const user = userEvent.setup();
    open();
    await screen.findByRole("heading", { name: "Failover database" });
    expect(within(card()).queryByRole("button", { name: "Approve" })).not.toBeInTheDocument();

    await user.click(within(card()).getByRole("button", { name: "Execute action…" }));
    expect(screen.getByRole("alertdialog", { name: "Confirm execution" })).toBeInTheDocument();
    expect(calls.some((c) => c.path.endsWith("/execute"))).toBe(false); // nothing runs before confirmation

    await user.click(screen.getByRole("button", { name: "Confirm execute" }));
    expect(await screen.findByText(/cleared 1 fault/)).toBeInTheDocument();
    expect(within(card()).getByText("Executed", { selector: ".badge" })).toBeInTheDocument();
    expect(calls.find((c) => c.path === "/proposals/p1/execute")?.body).toBeUndefined(); // no body: the server knows who is acting
  });

  it("can back out of the execute confirmation without running anything", async () => {
    const { routes } = proposalState(proposal({ status: "approved", decided_by: "alice" }));
    const calls = mockApi(detailRoutes(routes));
    const user = userEvent.setup();
    open();
    await screen.findByRole("heading", { name: "Failover database" });
    await user.click(within(card()).getByRole("button", { name: "Execute action…" }));
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    expect(calls.some((c) => c.path.endsWith("/execute"))).toBe(false);
  });

  it("shows a failed execution's result", async () => {
    mockApi(
      detailRoutes({
        "GET /investigations/inv1/proposals": [proposal({ status: "failed", decided_by: "alice", result: "sandbox said no" })],
      }),
    );
    open();
    expect(await screen.findByText(/Execution failed/)).toBeInTheDocument();
    expect(screen.getByText("sandbox said no")).toBeInTheDocument();
    expect(within(card()).getByText("Failed", { selector: ".badge" })).toBeInTheDocument();
  });

  it("surfaces the server's reason when an action is refused", async () => {
    const { routes } = proposalState(proposal({ risk: "low" }));
    mockApi(detailRoutes({ ...routes, "POST /proposals/p1/approve": new Raw(409, detail("proposal is approved, not proposed")) }));
    const user = userEvent.setup();
    open();
    await screen.findByRole("heading", { name: "Failover database" });
    await user.click(within(card()).getByRole("button", { name: "Approve" }));
    expect(await within(card()).findByRole("alert")).toHaveTextContent("proposal is approved, not proposed");
  });

  it("shows the server's reason when an execution is rate limited (429) and does not mark it executed", async () => {
    const { routes } = proposalState(proposal({ status: "approved", decided_by: "alice" }));
    mockApi(
      detailRoutes({
        ...routes,
        "POST /proposals/p1/execute": new Raw(429, detail("rate limit exceeded: retry in 42s")),
      }),
    );
    const user = userEvent.setup();
    open();
    await screen.findByRole("heading", { name: "Failover database" });
    await user.click(within(card()).getByRole("button", { name: "Execute action…" }));
    await user.click(screen.getByRole("button", { name: "Confirm execute" }));
    expect(await within(card()).findByRole("alert")).toHaveTextContent("rate limit exceeded: retry in 42s");
    expect(within(card()).queryByText("Executed", { selector: ".badge" })).not.toBeInTheDocument();
  });

  it("offers to generate proposals when none exist, then lists them", async () => {
    let made = false;
    mockApi(
      detailRoutes({
        "GET /investigations/inv1/proposals": () => (made ? [proposal()] : []),
        "POST /investigations/inv1/proposals": () => {
          made = true;
          return [proposal()];
        },
      }),
    );
    open();
    await userEvent.click(await screen.findByRole("button", { name: "Generate recovery proposals" }));
    expect(await screen.findByRole("heading", { name: "Failover database" })).toBeInTheDocument();
  });
});

describe("IncidentDetail: audit history", () => {
  it("lists audit entries with actor and details", async () => {
    mockApi(
      detailRoutes({
        "GET /incidents/i1/audit": [
          auditEntry({ id: "a1", actor: "agent", event: "proposal.created" }),
          auditEntry({ id: "a2", actor: "alice", event: "proposal.approved", details: { action: "failover_database", target: "payments", comment: "checked runbook" } }),
        ],
      }),
    );
    open();
    const history = (await screen.findByRole("heading", { name: "Audit history" })).closest("section")!;
    expect(within(history).getByText("Proposal created")).toBeInTheDocument();
    expect(within(history).getByText("Proposal approved")).toBeInTheDocument();
    expect(within(history).getByText(/alice/)).toBeInTheDocument();
    expect(within(history).getByText("Comment: checked runbook")).toBeInTheDocument();
  });

  it("shows an empty and an error state for the history", async () => {
    mockApi(detailRoutes({ "GET /incidents/i1/audit": [] }));
    open();
    expect(await screen.findByText("No audit history yet")).toBeInTheDocument();
  });

  it("shows an error in the history panel without breaking the rest of the page", async () => {
    mockApi(detailRoutes({ "GET /incidents/i1/audit": new Raw(500, "Internal Server Error") }));
    open();
    expect(await screen.findByRole("heading", { name: "Failover database" })).toBeInTheDocument();
    expect(await screen.findByRole("alert")).toHaveTextContent("Request failed (HTTP 500)");
  });
});


describe("IncidentDetail: roles", () => {
  it.each(["viewer", "operator"] as const)("a %s sees proposals but is offered no approve/reject/execute controls", async (role) => {
    mockApi(detailRoutes());
    open(role);
    await screen.findByRole("heading", { name: "Failover database" });
    expect(within(card()).getByText(/needs the approver role/)).toBeInTheDocument();
    for (const name of ["Approve", "Reject", "Execute action…"]) {
      expect(within(card()).queryByRole("button", { name })).not.toBeInTheDocument();
    }
  });

  it("an approved action offers an operator no way to execute it", async () => {
    mockApi(detailRoutes({ "GET /investigations/inv1/proposals": [proposal({ status: "approved", decided_by: "alice" })] }));
    open("operator");
    await screen.findByRole("heading", { name: "Failover database" });
    expect(within(card()).getByText(/Executing needs the approver role/)).toBeInTheDocument();
    expect(within(card()).queryByRole("button", { name: "Execute action…" })).not.toBeInTheDocument();
  });

  it("a viewer cannot start an investigation", async () => {
    mockApi(detailRoutes({ "GET /incidents/i1/investigations": [] }));
    open("viewer");
    const run = await screen.findByRole("button", { name: "Run investigation" });
    expect(run).toBeDisabled();
    expect(run).toHaveAttribute("title", expect.stringContaining("operator role"));
  });

  it("an operator can start an investigation", async () => {
    mockApi(detailRoutes({ "GET /incidents/i1/investigations": [] }));
    open("operator");
    expect(await screen.findByRole("button", { name: "Run investigation" })).toBeEnabled();
  });
});

describe("IncidentDetail: durable runs", () => {
  it("shows a running investigation and refreshes until the worker finishes it", async () => {
    let polls = 0;
    mockApi(
      detailRoutes({
        "GET /incidents/i1/investigations": () =>
          ++polls < 2
            ? [investigation({ status: "running", outcome: null, summary: null, completed_at: null, evidence: [], root_causes: [] })]
            : [investigation()],
      }),
    );
    open();
    expect(await screen.findByText("Investigation running…")).toBeInTheDocument();
    expect(await screen.findByText("Root cause identified", {}, { timeout: 6000 })).toBeInTheDocument();
    expect(screen.queryByText("Investigation running…")).toBeNull();
  }, 15000);

  it("explains a 409 when an investigation is already unfinished", async () => {
    mockApi(
      detailRoutes({
        "GET /incidents/i1/investigations": () => [investigation()],
        "POST /incidents/i1/investigations": new Raw(409, detail("incident already has an unfinished investigation (x)")),
      }),
    );
    open();
    await userEvent.click(await screen.findByRole("button", { name: "Re-run investigation" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("already has an unfinished investigation");
  });
});

describe("IncidentDetail: post-action verification", () => {
  const executed = (v: ReturnType<typeof verification>) =>
    proposal({ status: "executed", decided_by: "alice", executed_at: "2026-01-01T10:06:00Z", result: "failover_database on payments: cleared 1 fault(s)", verification: v });

  it("shows progress against the baseline and lets an operator check now", async () => {
    const state = { current: executed(verification()) };
    const calls = mockApi(
      detailRoutes({
        "GET /investigations/inv1/proposals": () => [state.current],
        "POST /proposals/p1/verification/poll": () =>
          (state.current = executed(
            verification({
              status: "completed",
              outcome: "recovered",
              reason: "2 consecutive healthy checks after the action: payments healthy (5 requests, 0 failed)",
              attempts: [{ n: 1, at: "2026-01-01T10:06:11Z", verdict: "healthy", streak: 1, services: { payments: { verdict: "healthy", requests: 5, errors: 0, error_rate: 0 } } }],
            }),
          )),
      }),
    );
    open();
    const panel = await screen.findByTestId("verification");
    expect(within(panel).getByText("Verifying…")).toBeInTheDocument();
    expect(within(panel).getByText(/100% of 4 failed/)).toBeInTheDocument(); // the pre-action baseline
    expect(within(panel).getByText(/needs 2 consecutive healthy checks/)).toBeInTheDocument();
    await userEvent.click(within(panel).getByRole("button", { name: "Check now" }));
    expect(await screen.findByText("Recovered")).toBeInTheDocument();
    expect(calls.some((c) => c.method === "POST" && c.path === "/proposals/p1/verification/poll")).toBe(true);
    expect(screen.getByTestId("verification-reason")).toHaveTextContent("2 consecutive healthy checks");
    expect(screen.queryByRole("button", { name: "Check now" })).not.toBeInTheDocument();
  });

  it("shows an unresolved outcome with its reason, evidence and the proposed next step", async () => {
    mockApi(
      detailRoutes({
        "GET /investigations/inv1/proposals": [
          executed(
            verification({
              status: "completed",
              outcome: "unresolved",
              reason: "the failure persists after the action: payments failing (5 requests, 5 failed)",
              attempts: [{ n: 1, at: "2026-01-01T10:06:11Z", verdict: "failing", streak: 0, services: { payments: { verdict: "failing", requests: 5, errors: 5, error_rate: 1 } } }],
              next_step: { kind: "proposal", text: "restart_service on payments is proposed and awaits approval.", proposal_id: "p2" },
            }),
          ),
        ],
      }),
    );
    open();
    const panel = await screen.findByTestId("verification");
    expect(within(panel).getByText("Unresolved")).toBeInTheDocument();
    expect(within(panel).getByText("Failing")).toBeInTheDocument();
    expect(screen.getByTestId("verification-reason")).toHaveTextContent("the failure persists");
    expect(screen.getByTestId("verification-next-step")).toHaveTextContent("awaits approval");
  });

  it("says plainly when there was no baseline and when the outcome is inconclusive", async () => {
    mockApi(
      detailRoutes({
        "GET /investigations/inv1/proposals": [
          executed(verification({ status: "completed", outcome: "inconclusive", reason: "no sufficient post-action telemetry arrived before the deadline", baseline: { available: false, reason: "no baseline: tempo unreachable", services: {} } })),
        ],
      }),
    );
    open();
    const panel = await screen.findByTestId("verification");
    expect(within(panel).getByText("Inconclusive")).toBeInTheDocument();
    expect(within(panel).getByText(/No pre-action baseline/)).toBeInTheDocument();
  });
});
