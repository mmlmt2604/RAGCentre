import { useEffect } from "react";
import { Navigate, Outlet, useLocation } from "react-router";
import { ApiError } from "../../api/client";
import { useAuthConfig, useMe } from "../../api/hooks";
import { setScope } from "../../api/scope";
import { AccountDisabled, GateLoading, Unreachable } from "./screens";
import { WorkspaceProvider } from "./Workspace";

/** No account yet, and setup isn't offered on this bind: the operator must run the CLI. */
export function NoAccount() {
  return (
    <div className="auth-layout">
      <div className="auth-card">
        <h1>Set up your account</h1>
        <p className="auth-card__lead">
          This RAGCentre server has no account yet, and first-run setup is not available from this address. Create one from the server's
          shell:
        </p>
        <pre className="auth-command">
          <code>ragcentre account init</code>
        </pre>
        <p className="auth-card__hint">Then refresh this page to sign in.</p>
      </div>
    </div>
  );
}

/**
 * The authenticated side of the router. Without an account yet it sends the visitor to setup; without a
 * session it sends them to sign in and brings them back to the same address afterwards. A session that
 * ended says so (the server tells an ended session from none), and an account an administrator disabled
 * gets its own screen, shown only to someone whose session exists.
 */
export function RequireAuth() {
  const config = useAuthConfig();
  const me = useMe();
  const location = useLocation();

  const problem = me.error instanceof ApiError ? me.error : null;
  const signedIn = me.isSuccess;
  useEffect(() => {
    // Without a session no one's data stays in memory, whoever asks next.
    if (!signedIn) setScope({ actor: null, team: null });
  }, [signedIn]);

  const cfg = config.data;

  // A signed-in session always wins, even over a config that is still refetching after login/setup.
  if (me.isSuccess) return <WorkspaceProvider key={me.data.id} me={me.data}><Outlet /></WorkspaceProvider>;

  if (problem?.code === "user_disabled") return <AccountDisabled />;

  // The server does not answer: say so, and let the person try again.
  if (problem?.isNetwork || (config.isError && !config.data)) {
    return (
      <Unreachable
        onRetry={() => {
          void config.refetch();
          void me.refetch();
        }}
      />
    );
  }

  // First-run setup (no account yet): offer it in the browser when this bind allows it. A fresh
  // install has auth_required false, so this must come before the session check.
  if (cfg?.setup_required) {
    return cfg.setup_allowed ? <Navigate to="/setup" replace state={{ from: location }} /> : <NoAccount />;
  }

  // An account exists: require a signed-in session, or send the visitor to sign in.
  if (cfg?.auth_required) {
    if (me.isLoading) return <GateLoading />;
    return <Navigate to="/login" replace state={{ from: location, ended: problem?.code === "session_expired" }} />;
  }

  // Config still loading, or auth not required and nothing to set up: nothing to show yet.
  return <GateLoading />;
}
