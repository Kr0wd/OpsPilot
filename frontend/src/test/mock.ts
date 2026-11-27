import { vi } from "vitest";

/** A raw HTTP reply (for error statuses and non-JSON bodies). */
export class Raw {
  constructor(
    public status: number,
    public text = "",
  ) {}
}

export interface Call {
  method: string;
  path: string;
  body: unknown;
}

type Reply = unknown | Raw | Error;
type Route = Reply | ((call: Call) => Reply);

/**
 * Replaces global fetch with a route table keyed "METHOD /path" (the /api prefix is stripped).
 * A route may be a value (sent as JSON 200), a Raw reply, an Error (network failure), or a
 * function of the call returning any of those. Unrouted requests fail the test loudly.
 */
export function mockApi(routes: Record<string, Route>) {
  const calls: Call[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      const call: Call = {
        method: init?.method ?? "GET",
        path: String(url).replace(/^\/api/, ""),
        body: init?.body ? JSON.parse(String(init.body)) : undefined,
      };
      calls.push(call);
      const route = routes[`${call.method} ${call.path}`];
      if (route === undefined) throw new Error(`unmocked request: ${call.method} ${call.path}`);
      const reply = typeof route === "function" ? (route as (c: Call) => Reply)(call) : route;
      if (reply instanceof Error) throw reply;
      if (reply instanceof Raw) return new Response(reply.text, { status: reply.status });
      return new Response(JSON.stringify(reply), { status: 200 });
    }),
  );
  return calls;
}

export const networkDown = () => new TypeError("Failed to fetch");
