import { useEffect, useState } from "react";
import { UNAUTHORIZED_EVENT, api, clearToken, getToken, setToken } from "./api";
import { SignIn } from "./components/SignIn";
import { UserContext, useAsync, useRoute } from "./hooks";
import { IncidentDetail } from "./pages/IncidentDetail";
import { IncidentList } from "./pages/IncidentList";
import { ErrorState, Loading, StatusBadge } from "./ui";

const POLL_MS = 15_000;

export function App() {
  const route = useRoute();
  const health = useAsync(api.health, []);
  const reloadHealth = health.reload;
  useEffect(() => {
    const t = setInterval(reloadHealth, POLL_MS);
    return () => clearInterval(t);
  }, [reloadHealth]);

  const [token, setTokenState] = useState(getToken);
  const [signInError, setSignInError] = useState<string | null>(null);
  const me = useAsync(() => (token ? api.me() : Promise.resolve(null)), [token]);

  // Any 401 (expired/revoked/wrong token) sends the user back to sign-in.
  useEffect(() => {
    const onUnauthorized = (e: Event) => {
      clearToken();
      setTokenState(null);
      const expired = (e as CustomEvent<string>).detail === "token expired";
      setSignInError(expired ? "Your token has expired. Sign in with a new one." : "That token was not accepted. Sign in again.");
    };
    window.addEventListener(UNAUTHORIZED_EVENT, onUnauthorized);
    return () => window.removeEventListener(UNAUTHORIZED_EVENT, onUnauthorized);
  }, []);

  const signOut = () => {
    clearToken();
    setTokenState(null);
    setSignInError(null);
  };

  const down = !!health.error;
  return (
    <>
      <header className="topbar">
        <a className="brand" href="#/">
          <span className="logo" aria-hidden="true" />
          OpsPilot
        </a>
        <div className="topbar-right">
          {me.data && (
            <span className="whoami">
              {me.data.name} <StatusBadge value={me.data.role} />
              <button className="link" onClick={signOut}>
                Sign out
              </button>
            </span>
          )}
          <span className={`api-status ${down ? "down" : health.data ? "up" : ""}`} role="status">
            {down ? "API unreachable" : health.data ? "API connected" : "Connecting…"}
          </span>
        </div>
      </header>
      {down && (
        <div className="banner" role="alert">
          <span>Cannot reach the OpsPilot API. Data shown may be stale and actions will fail until it is back.</span>
          <button className="btn" onClick={reloadHealth}>
            Retry
          </button>
        </div>
      )}
      <main className="content">
        {!token ? (
          <SignIn
            error={signInError}
            onSubmit={(t) => {
              setToken(t);
              setSignInError(null);
              setTokenState(t);
            }}
          />
        ) : me.loading && !me.data ? (
          <Loading label="Checking your access…" />
        ) : me.error ? (
          <ErrorState error={me.error} onRetry={me.reload} />
        ) : (
          <UserContext.Provider value={me.data ?? null}>
            {route.name === "incident" ? <IncidentDetail key={route.id} id={route.id} /> : <IncidentList />}
          </UserContext.Provider>
        )}
      </main>
    </>
  );
}
