import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";
import { App } from "./App";
import { getToken, setToken } from "./api";
import { detailRoutes } from "./test/fixtures";
import { Raw, mockApi, networkDown } from "./test/mock";

const TOKEN = "alice-token-0123456789abcdef";
const ALICE = { name: "alice", role: "approver" };

afterEach(() => {
  window.location.hash = "";
});

const signedIn = () => setToken(TOKEN);

describe("App shell", () => {
  it("shows the API as connected and who is signed in", async () => {
    signedIn();
    mockApi({ "GET /health": { status: "ok" }, "GET /auth/me": ALICE, "GET /incidents": [] });
    render(<App />);
    expect(await screen.findByText("API connected")).toBeInTheDocument();
    expect(await screen.findByText("alice")).toBeInTheDocument();
    expect(screen.getByText("Approver")).toBeInTheDocument();
    expect(screen.queryByText(/Cannot reach the OpsPilot API\. Data/)).not.toBeInTheDocument();
  });

  it("shows a banner when the backend is unreachable and clears it after a successful retry", async () => {
    signedIn();
    let up = false;
    mockApi({
      "GET /health": () => (up ? { status: "ok" } : networkDown()),
      "GET /auth/me": ALICE,
      "GET /incidents": [],
    });
    render(<App />);
    expect(await screen.findByText(/Data shown may be stale/)).toBeInTheDocument();
    expect(screen.getByText("API unreachable", { selector: ".api-status" })).toBeInTheDocument();

    up = true;
    await userEvent.click(screen.getAllByRole("button", { name: "Retry" })[0]);
    await waitFor(() => expect(screen.queryByText(/Data shown may be stale/)).not.toBeInTheDocument());
    expect(screen.getByText("API connected")).toBeInTheDocument();
  });

  it("routes the URL hash to the incident page", async () => {
    signedIn();
    window.location.hash = "#/incidents/i1";
    mockApi({ "GET /health": { status: "ok" }, "GET /auth/me": ALICE, ...detailRoutes() });
    render(<App />);
    expect(await screen.findByRole("heading", { name: "Checkout returning 502s" })).toBeInTheDocument();
  });
});

describe("Sign-in", () => {
  it("asks for a token before showing anything, and requests no data until it has one", async () => {
    const calls = mockApi({ "GET /health": { status: "ok" } });
    render(<App />);
    expect(await screen.findByRole("form", { name: "Sign in" })).toBeInTheDocument();
    expect(screen.queryByText("Incidents")).not.toBeInTheDocument();
    expect(calls.filter((c) => c.path !== "/health")).toEqual([]); // nothing but the health probe
  });

  it("signs in with a valid token and sends it as a bearer token", async () => {
    const calls = mockApi({ "GET /health": { status: "ok" }, "GET /auth/me": ALICE, "GET /incidents": [] });
    render(<App />);
    const user = userEvent.setup();
    const field = await screen.findByLabelText("Access token");
    expect(field).toHaveAttribute("type", "password"); // not shown on screen
    await user.type(field, TOKEN);
    await user.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByRole("heading", { name: "Incidents" })).toBeInTheDocument();
    expect(getToken()).toBe(TOKEN);
    const paths = calls.map((x) => x.path).filter((x) => x !== "/health");
    expect(paths.indexOf("/auth/me")).toBe(0); // identity is checked before any data is requested
    expect(paths).toContain("/incidents");
    const headers = (fetch as unknown as { mock: { calls: [string, RequestInit][] } }).mock.calls
      .filter(([url]) => url.endsWith("/auth/me"))
      .map(([, init]) => init.headers as Record<string, string>);
    expect(headers[0].Authorization).toBe(`Bearer ${TOKEN}`);
  });

  it("rejects a wrong token, forgets it, and says so", async () => {
    const calls = mockApi({
      "GET /health": { status: "ok" },
      "GET /auth/me": new Raw(401, JSON.stringify({ detail: "missing or invalid token" })),
    });
    render(<App />);
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("Access token"), "not-a-real-token-0123456789");
    await user.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("That token was not accepted");
    expect(getToken()).toBeNull();
    // an unvalidated token must never be used to request data (real-browser bug: the list fetched with it)
    expect(calls.filter((c) => c.path !== "/health").map((c) => c.path)).toEqual(["/auth/me"]);
    expect(screen.getByRole("form", { name: "Sign in" })).toBeInTheDocument();
  });

  it("says the token has expired when the server reports expiry", async () => {
    signedIn();
    mockApi({
      "GET /health": { status: "ok" },
      "GET /auth/me": new Raw(401, JSON.stringify({ detail: "token expired" })),
    });
    render(<App />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Your token has expired");
    expect(getToken()).toBeNull();
  });

  it("returns to sign-in when a later request is refused with 401 (token revoked)", async () => {
    signedIn();
    mockApi({
      "GET /health": { status: "ok" },
      "GET /auth/me": ALICE,
      "GET /incidents": new Raw(401, JSON.stringify({ detail: "missing or invalid token" })),
    });
    render(<App />);
    expect(await screen.findByRole("form", { name: "Sign in" })).toBeInTheDocument();
    expect(getToken()).toBeNull();
  });

  it("signs out: the token is forgotten and the data disappears", async () => {
    signedIn();
    mockApi({ "GET /health": { status: "ok" }, "GET /auth/me": ALICE, "GET /incidents": [] });
    render(<App />);
    await userEvent.click(await screen.findByRole("button", { name: "Sign out" }));
    expect(await screen.findByRole("form", { name: "Sign in" })).toBeInTheDocument();
    expect(getToken()).toBeNull();
  });

  it("does not mistake an unreachable API for a bad token (keeps the token, offers retry)", async () => {
    signedIn();
    mockApi({ "GET /health": { status: "ok" }, "GET /auth/me": networkDown() });
    render(<App />);
    expect(await screen.findByRole("alert")).toHaveTextContent("API unreachable");
    expect(getToken()).toBe(TOKEN);
  });
});
