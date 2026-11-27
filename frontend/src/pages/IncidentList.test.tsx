import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { incident } from "../test/fixtures";
import { renderAs } from "../test/render";
import { Raw, mockApi, networkDown } from "../test/mock";
import { IncidentList } from "./IncidentList";

const rows = [
  incident({ id: "i1", title: "Checkout returning 502s", service: "gateway", severity: "critical", status: "investigating" }),
  incident({ id: "i2", title: "Slow order history", service: "orders", severity: "low", status: "resolved" }),
];

describe("IncidentList", () => {
  it("shows a loading state, then incidents with severity, status and service", async () => {
    mockApi({ "GET /incidents": rows });
    renderAs(<IncidentList />);
    expect(screen.getByRole("status")).toHaveTextContent("Loading incidents");

    const link = await screen.findByRole("link", { name: "Checkout returning 502s" });
    expect(link).toHaveAttribute("href", "#/incidents/i1");
    const row = link.closest("tr")!;
    expect(within(row).getByText("Critical")).toBeInTheDocument();
    expect(within(row).getByText("Investigating")).toBeInTheDocument();
    expect(within(row).getByText("gateway")).toBeInTheDocument();
    expect(screen.getByText(/1 investigating/)).toBeInTheDocument();
  });

  it("shows an empty state", async () => {
    mockApi({ "GET /incidents": [] });
    renderAs(<IncidentList />);
    expect(await screen.findByText("No incidents yet")).toBeInTheDocument();
  });

  it("shows an error state and recovers on retry", async () => {
    let healthy = false;
    mockApi({ "GET /incidents": () => (healthy ? rows : new Raw(500, "Internal Server Error")) });
    renderAs(<IncidentList />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Request failed (HTTP 500)");

    healthy = true;
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("link", { name: "Slow order history" })).toBeInTheDocument();
  });

  it("shows a distinct backend-unavailable state", async () => {
    mockApi({ "GET /incidents": networkDown() });
    renderAs(<IncidentList />);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("API unreachable");
    expect(alert).toHaveTextContent("Cannot reach the OpsPilot API");
  });

  it("filters by severity, status and search text", async () => {
    mockApi({ "GET /incidents": rows });
    const user = userEvent.setup();
    renderAs(<IncidentList />);
    await screen.findByRole("link", { name: "Slow order history" });

    await user.selectOptions(screen.getByLabelText("Filter by severity"), "critical");
    expect(screen.queryByRole("link", { name: "Slow order history" })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Checkout returning 502s" })).toBeInTheDocument();

    await user.selectOptions(screen.getByLabelText("Filter by severity"), "");
    await user.selectOptions(screen.getByLabelText("Filter by status"), "resolved");
    expect(screen.queryByRole("link", { name: "Checkout returning 502s" })).not.toBeInTheDocument();

    await user.selectOptions(screen.getByLabelText("Filter by status"), "");
    await user.type(screen.getByLabelText("Search incidents"), "nothing-matches");
    expect(screen.getByText("No incidents match these filters")).toBeInTheDocument();
  });

  it("creates an incident and navigates to it", async () => {
    const calls = mockApi({
      "GET /incidents": rows,
      "POST /incidents": incident({ id: "new1", title: "DB slow", service: "payments" }),
    });
    const user = userEvent.setup();
    renderAs(<IncidentList />);
    await screen.findByRole("link", { name: "Slow order history" });

    await user.click(screen.getByRole("button", { name: "New incident" }));
    const form = screen.getByRole("form", { name: "New incident" });
    const submit = within(form).getByRole("button", { name: "Create incident" });
    expect(submit).toBeDisabled(); // title and service are required
    await user.type(within(form).getByLabelText("Title"), "DB slow");
    await user.type(within(form).getByLabelText("Affected service"), "payments");
    await user.click(submit);

    await waitFor(() => expect(window.location.hash).toBe("#/incidents/new1"));
    expect(calls.find((c) => c.method === "POST")?.body).toMatchObject({ title: "DB slow", service: "payments", severity: "high" });
  });

  it("only operators and above can start a new incident", async () => {
    mockApi({ "GET /incidents": rows });
    renderAs(<IncidentList />, "viewer");
    await screen.findByRole("link", { name: "Slow order history" });
    const button = screen.getByRole("button", { name: "New incident" });
    expect(button).toBeDisabled();
    expect(button).toHaveAttribute("title", expect.stringContaining("operator role"));
  });
});
