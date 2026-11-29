import { useState, type FormEvent } from "react";
import { Link, useNavigate, useParams } from "react-router";
import { ApiError } from "../../api/client";
import { useRedeemSetupLink, useSetupLink } from "../../api/hooks";
import { Button } from "../../components/Button";
import { Field, TextInput } from "../../components/Field";
import { ROLE_LABEL } from "./capabilities";

const MIN_PASSWORD = 15;

function Dead({ expired }: { expired: boolean }) {
  return (
    <div className="auth-form">
      <header className="auth-head">
        <h1>{expired ? "This link has expired" : "This link can't be used"}</h1>
        <p>
          {expired
            ? "Setup links work for a limited time. Ask the person who invited you, or an administrator, for a new one."
            : "It may have been used already, or replaced by a newer link. Ask the person who invited you, or an administrator, for a new one."}
        </p>
      </header>
      <Link to="/login" className="inline-link">
        Go to sign in
      </Link>
    </div>
  );
}

/** Open a setup link: choose a password, join the team the link names, and land signed in. */
export function Join() {
  const { token = "" } = useParams();
  const navigate = useNavigate();
  const link = useSetupLink(token);
  const redeem = useRedeemSetupLink(token);
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");

  if (link.isLoading) {
    return (
      <p className="auth-loading" role="status">
        <span className="rc-spinner" aria-hidden /> Checking your link…
      </p>
    );
  }
  const problem = link.error instanceof ApiError ? link.error : null;
  if (link.isError) return <Dead expired={problem?.code === "setup_link_expired"} />;
  const info = link.data;
  if (!info) return null;

  const failure = redeem.error instanceof ApiError ? redeem.error : null;
  // A link that stopped working while the page was open reads like one that never did.
  if (failure && (failure.status === 404 || failure.status === 410)) return <Dead expired={failure.code === "setup_link_expired"} />;

  const passwordError = password.length > 0 && password.length < MIN_PASSWORD ? `At least ${MIN_PASSWORD} characters.` : null;
  const confirmError = confirm && confirm !== password ? "Passwords do not match." : null;
  const blocked = !password || Boolean(passwordError || confirmError);

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (blocked) return;
    redeem.mutate(password, { onSuccess: () => navigate("/", { replace: true }) });
  };

  return (
    <form className="auth-form" onSubmit={submit} noValidate>
      <header className="auth-head">
        <h1>Choose your password</h1>
        <p>
          {info.team_name && info.role ? (
            <>
              You are joining <strong>{info.team_name}</strong> as {ROLE_LABEL[info.role].toLowerCase()}.
            </>
          ) : (
            "You are setting up your account."
          )}{" "}
          Your username is <strong className="mono">{info.username}</strong>.
        </p>
      </header>
      <Field label="Password" hint={`At least ${MIN_PASSWORD} characters.`} error={passwordError}>
        {(a) => <TextInput {...a} type="password" value={password} onChange={(e) => setPassword(e.target.value)} autoComplete="new-password" autoFocus data-autofocus />}
      </Field>
      <Field label="Confirm password" error={confirmError}>
        {(a) => <TextInput {...a} type="password" value={confirm} onChange={(e) => setConfirm(e.target.value)} autoComplete="new-password" />}
      </Field>
      {failure ? (
        <div className="form-error" role="alert">
          <strong>{failure.status === 422 ? failure.message : "That did not work. Check the password and try again, or ask for a new link."}</strong>
        </div>
      ) : null}
      <Button type="submit" variant="primary" loading={redeem.isPending} disabled={blocked}>
        Set password and sign in
      </Button>
    </form>
  );
}
