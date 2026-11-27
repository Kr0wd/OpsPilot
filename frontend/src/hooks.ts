import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import type { Me, Role } from "./types";

export interface Async<T> {
  data: T | undefined;
  error: unknown;
  loading: boolean;
  reload: () => void;
}

/**
 * Runs `load` on mount and whenever `deps` change; ignores results of superseded calls.
 *
 * Results belong to the deps that produced them: in the render where `deps` change, the previous deps'
 * data/error are NOT returned (that would, e.g., let a page act on the previous token's "me" for one
 * render). `reload()` keeps showing the current data while it refetches.
 */
export function useAsync<T>(load: () => Promise<T>, deps: unknown[]): Async<T> {
  const key = JSON.stringify(deps);
  const [state, setState] = useState<{ key: string; data?: T; error?: unknown; loading: boolean }>({ key, loading: true });
  const [tick, setTick] = useState(0);
  const loadRef = useRef(load);
  loadRef.current = load;

  useEffect(() => {
    let current = true;
    setState((s) => ({ key, data: s.key === key ? s.data : undefined, loading: true }));
    loadRef.current().then(
      (data) => current && setState({ key, data, loading: false }),
      (error) => current && setState({ key, error, loading: false }),
    );
    return () => {
      current = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, tick]);

  const reload = useCallback(() => setTick((t) => t + 1), []);
  const view = state.key === key ? state : { loading: true as const, data: undefined, error: undefined };
  return { data: view.data, error: view.error, loading: view.loading, reload };
}

/** The route is the URL hash: "#/" (list) or "#/incidents/<id>". */
export function useRoute(): { name: "list" } | { name: "incident"; id: string } {
  const read = () => window.location.hash.replace(/^#/, "");
  const [hash, setHash] = useState(read);
  useEffect(() => {
    const on = () => setHash(read());
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  const m = /^\/incidents\/([\w-]+)$/.exec(hash);
  return m ? { name: "incident", id: m[1] } : { name: "list" };
}

/** The signed-in user. Components treat "no user" as the least privileged case. */
export const UserContext = createContext<Me | null>(null);
export const useUser = () => useContext(UserContext);

const RANK: Record<Role, number> = { viewer: 0, operator: 1, approver: 2 };

/** Whether the signed-in user holds at least `role`. The server enforces the same rule. */
export function useCan(role: Role): boolean {
  const user = useUser();
  return !!user && RANK[user.role] >= RANK[role];
}
