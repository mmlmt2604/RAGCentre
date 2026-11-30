import { useState, type FormEvent } from "react";
import { Navigate, useLocation, useNavigate, useSearchParams } from "react-router";
import { ApiError } from "../../api/client";
import { useAuthConfig, useLogin, useMe } from "../../api/hooks";
import { Button } from "../../components/Button";
import { Field, TextInput } from "../../components/Field";

/** Sign in to an existing account (browser sessions; automation uses API keys instead). */
export function Login() {
  const navigate = useNavigate();
  const location = useLocation();
  const config = useAuthConfig();
  const me = useMe();
  const login = useLogin();
  const [params] = useSearchParams();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");

  const state = location.state as { from?: { pathname?: string; search?: string; hash?: string }; ended?: boolean } | null;
  // Back to the same page, with its query and anchor, once signed in again.
  const from = state?.from?.pathname ? `${state.from.pathname}${state.from.search ?? ""}${state.from.hash ?? ""}` : "/";
  const ended = state?.ended === true;

  if (me.isSuccess) return <Navigate to={from} replace />;
  if (config.data?.setup_required) return <Navigate to="/setup" replace />;

  const submit = (e: FormEvent) => {
    e.preventDefault();
    login.mutate({ username, password }, { onSuccess: () => navigate(from, { replace: true }) });
  };

  const error = login.error instanceof ApiError ? login.error : null;
  const sso = config.data?.sso_enabled === true;
  const ssoFailed = params.get("sso") === "failed";
  const passwordForOthers = config.data?.local_login_enabled !== false;
  const startSso = () => window.location.assign(`/v1/auth/oidc/start?return_to=${encodeURIComponent(from)}`);

  return (
    <form className="auth-form" onSubmit={submit} noValidate>
      <header className="auth-head">
        <h1>Sign in</h1>
        <p>Your session is a cookie in this browser. Automation uses a team's keys instead, under Team settings.</p>
      </header>
      {ended && !error && !ssoFailed ? (
        <div className="form-notice" role="status">
          <strong>Your session ended.</strong> Sign in again to pick up where you left off.
        </div>
      ) : null}
      {ssoFailed ? (
        <div className="form-error" role="alert">
          <strong>Single sign-on did not work.</strong> Try again, or ask an administrator if it keeps happening.
        </div>
      ) : null}
      {sso ? (
        <Button variant="primary" onClick={startSso}>
          Sign in with single sign-on
        </Button>
      ) : null}
      {sso ? <p className="auth-or">{passwordForOthers ? "or use a password" : "Passwords are for local administrators only."}</p> : null}
      <Field label="Username">
        {(a) => (
          <TextInput {...a} value={username} onChange={(e) => setUsername(e.target.value)} autoComplete="username" autoFocus data-autofocus />
        )}
      </Field>
      <Field label="Password">
        {(a) => <TextInput {...a} type="password" value={password} onChange={(e) => setPassword(e.target.value)} autoComplete="current-password" />}
      </Field>
      {error ? (
        <div className="form-error" role="alert">
          <strong>{error.message}</strong>
        </div>
      ) : null}
      <Button type="submit" variant="primary" loading={login.isPending} disabled={!username.trim() || !password}>
        Sign in
      </Button>
    </form>
  );
}
