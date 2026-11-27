import { useState } from "react";

interface Props {
  onSubmit: (token: string) => void;
  error?: string | null;
}

/** Asks for the API access token. It is kept for the browser tab only (sessionStorage). */
export function SignIn({ onSubmit, error }: Props) {
  const [token, setToken] = useState("");
  return (
    <form
      className="panel signin"
      aria-label="Sign in"
      onSubmit={(e) => {
        e.preventDefault();
        onSubmit(token.trim());
      }}
    >
      <h2>Sign in</h2>
      <p className="muted">Enter the access token issued to you. Your role (viewer, operator or approver) decides what you can do.</p>
      <label>
        Access token
        <input id="access-token" name="token" type="password" value={token} onChange={(e) => setToken(e.target.value)} autoComplete="off" autoFocus />
      </label>
      {error && (
        <p className="inline-error" role="alert">
          {error}
        </p>
      )}
      <div className="btn-row">
        <button className="btn primary" type="submit" disabled={!token.trim()}>
          Sign in
        </button>
      </div>
    </form>
  );
}
