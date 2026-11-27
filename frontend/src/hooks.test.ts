import { act, renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { useAsync } from "./hooks";

const later = <T,>(value: T) => new Promise<T>((resolve) => setTimeout(() => resolve(value), 10));

describe("useAsync", () => {
  it("loads, then exposes data", async () => {
    const { result } = renderHook(() => useAsync(() => later("a"), []));
    expect(result.current).toMatchObject({ loading: true, data: undefined });
    await waitFor(() => expect(result.current.data).toBe("a"));
    expect(result.current.loading).toBe(false);
  });

  it("does not return the previous deps' data in the render where deps change", async () => {
    // Real-browser bug: after the token changed, the previous (resolved) result was still returned for one
    // render, so the page treated an unchecked token as validated.
    const seen: { dep: string; data: string | undefined; loading: boolean }[] = [];
    const { result, rerender } = renderHook(
      ({ dep }) => {
        const r = useAsync(() => later(`for-${dep}`), [dep]);
        seen.push({ dep, data: r.data, loading: r.loading });
        return r;
      },
      { initialProps: { dep: "one" } },
    );
    await waitFor(() => expect(result.current.data).toBe("for-one"));

    seen.length = 0;
    rerender({ dep: "two" });
    expect(seen[0]).toEqual({ dep: "two", data: undefined, loading: true }); // first render with the new deps
    await waitFor(() => expect(result.current.data).toBe("for-two"));
    expect(seen.every((s) => s.dep !== "two" || s.data !== "for-one")).toBe(true);
  });

  it("does not return the previous deps' error either", async () => {
    const { result, rerender } = renderHook(
      ({ dep }) => useAsync(() => (dep === "bad" ? Promise.reject(new Error("boom")) : later("fine")), [dep]),
      { initialProps: { dep: "bad" } },
    );
    await waitFor(() => expect(result.current.error).toBeInstanceOf(Error));
    rerender({ dep: "good" });
    expect(result.current.error).toBeUndefined();
    expect(result.current.loading).toBe(true);
    await waitFor(() => expect(result.current.data).toBe("fine"));
  });

  it("keeps the current data visible while reload() refetches", async () => {
    let n = 0;
    const { result } = renderHook(() => useAsync(() => later(++n), []));
    await waitFor(() => expect(result.current.data).toBe(1));
    act(() => result.current.reload());
    expect(result.current).toMatchObject({ data: 1, loading: true }); // no flash of an empty state
    await waitFor(() => expect(result.current.data).toBe(2));
  });

  it("ignores a superseded call that resolves late", async () => {
    const slow = (v: string, ms: number) => new Promise<string>((r) => setTimeout(() => r(v), ms));
    const { result, rerender } = renderHook(({ dep }) => useAsync(() => slow(dep, dep === "slow" ? 60 : 5), [dep]), {
      initialProps: { dep: "slow" },
    });
    rerender({ dep: "fast" });
    await waitFor(() => expect(result.current.data).toBe("fast"));
    await new Promise((r) => setTimeout(r, 100));
    expect(result.current.data).toBe("fast");
  });
});
