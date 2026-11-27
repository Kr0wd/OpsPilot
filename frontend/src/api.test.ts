import { describe, expect, it, vi } from "vitest";
import { ApiError, BackendUnavailableError, UNAUTHORIZED_EVENT, api, setToken } from "./api";
import { Raw, mockApi, networkDown } from "./test/mock";

describe("api client", () => {
  it("parses JSON responses", async () => {
    mockApi({ "GET /incidents": [{ id: "i1" }] });
    expect(await api.listIncidents()).toEqual([{ id: "i1" }]);
  });

  it("sends method and JSON body", async () => {
    const calls = mockApi({ "POST /proposals/p1/approve": { id: "p1" } });
    await api.decide("p1", "approve", "checked");
    // identity is the server's business (from the token): the client sends only the comment
    expect(calls[0]).toEqual({ method: "POST", path: "/proposals/p1/approve", body: { comment: "checked" } });
  });

  it("sends the bearer token when signed in, and none when not", async () => {
    const calls = mockApi({ "GET /incidents": [] });
    await api.listIncidents();
    setToken("secret-token-value-0123456789");
    await api.listIncidents();
    const headers = (fetch as unknown as { mock: { calls: [string, RequestInit][] } }).mock.calls.map(([, init]) => init.headers as Record<string, string>);
    expect(headers[0].Authorization).toBeUndefined();
    expect(headers[1].Authorization).toBe("Bearer secret-token-value-0123456789");
    expect(calls).toHaveLength(2);
  });

  it("announces a 401 so the app can return to sign-in, and still raises the error", async () => {
    mockApi({ "GET /auth/me": new Raw(401, JSON.stringify({ detail: "missing or invalid token" })) });
    const seen = vi.fn();
    window.addEventListener(UNAUTHORIZED_EVENT, seen);
    await expect(api.me()).rejects.toMatchObject({ status: 401 });
    window.removeEventListener(UNAUTHORIZED_EVENT, seen);
    expect(seen).toHaveBeenCalledTimes(1);
  });

  it("does not treat a 403 as a sign-out", async () => {
    mockApi({ "POST /proposals/p1/approve": new Raw(403, JSON.stringify({ detail: "this action requires the approver role" })) });
    const seen = vi.fn();
    window.addEventListener(UNAUTHORIZED_EVENT, seen);
    await expect(api.decide("p1", "approve", "x")).rejects.toMatchObject({ status: 403, message: "this action requires the approver role" });
    window.removeEventListener(UNAUTHORIZED_EVENT, seen);
    expect(seen).not.toHaveBeenCalled();
  });

  it("raises ApiError with the server's detail text", async () => {
    mockApi({ "POST /proposals/p1/execute": new Raw(409, JSON.stringify({ detail: "proposal is proposed" })) });
    await expect(api.execute("p1")).rejects.toMatchObject({ status: 409, message: "proposal is proposed" });
  });

  it("joins validation errors", async () => {
    mockApi({ "POST /incidents": new Raw(422, JSON.stringify({ detail: [{ msg: "too short" }, { msg: "bad severity" }] })) });
    await expect(api.createIncident({ title: "", description: "", service: "", severity: "low" })).rejects.toThrow(
      "too short; bad severity",
    );
  });

  it("treats a network failure as backend unavailable", async () => {
    mockApi({ "GET /health": networkDown() });
    await expect(api.health()).rejects.toBeInstanceOf(BackendUnavailableError);
  });

  it.each([502, 504])("treats proxy status %i as backend unavailable", async (status) => {
    mockApi({ "GET /health": new Raw(status, "Bad Gateway") });
    await expect(api.health()).rejects.toBeInstanceOf(BackendUnavailableError);
  });

  it("treats an empty-bodied 500 (dev proxy, nothing listening) as unavailable, but a real 500 as an error", async () => {
    mockApi({ "GET /health": new Raw(500, "") });
    await expect(api.health()).rejects.toBeInstanceOf(BackendUnavailableError);
    mockApi({ "GET /health": new Raw(500, "Internal Server Error") });
    await expect(api.health()).rejects.toBeInstanceOf(ApiError);
  });
});
