import { Link2, Plus, UserCheck, UserX } from "lucide-react";
import { useState, type FormEvent } from "react";
import { ApiError } from "../../api/client";
import { useCreateUser, usePatchUser, useReissueSetupLink, useTeams, useUserKeys, useUsers } from "../../api/hooks";
import type { SetupLink, TeamRole, User } from "../../api/types";
import { Button, IconButton } from "../../components/Button";
import { CodeBlock } from "../../components/Code";
import { ConfirmDialog, Dialog } from "../../components/Dialog";
import { Checkbox, Field, Select, TextInput } from "../../components/Field";
import { ErrorState, SkeletonRows } from "../../components/States";
import { Badge } from "../../components/Status";
import { absoluteTime } from "../../lib/format";
import { nextStep } from "../../lib/errors";
import { useToast } from "../../lib/toast";
import { ROLE_LABEL } from "../auth/capabilities";
import { KeysToRevoke } from "../keys/KeysToRevoke";
import { AdminNav } from "./AdminNav";

function Problem({ error }: { error: unknown }) {
  const api = error instanceof ApiError ? error : null;
  return (
    <div className="form-error" role="alert">
      <strong>{api?.message ?? String(error)}</strong>
      {nextStep(error) ? <p>{nextStep(error)}</p> : null}
    </div>
  );
}

const linkUrl = (link: SetupLink) => `${window.location.origin}/join/${link.token}`;

function SetupLinkDialog({ username, link, onClose }: { username: string; link: SetupLink | null; onClose: () => void }) {
  return (
    <Dialog open={link !== null} onClose={onClose} title={`Setup link for ${username}`} footer={<Button variant="primary" onClick={onClose}>Done</Button>}>
      {link ? (
        <>
          <p>Send this link to {username}. They choose their password with it. It works once and expires {absoluteTime(link.expires_at)}.</p>
          <CodeBlock code={linkUrl(link)} label="Setup link" copyLabel />
        </>
      ) : null}
    </Dialog>
  );
}

function NewUser({ onCreated }: { onCreated: (username: string, link: SetupLink) => void }) {
  const teams = useTeams(true);
  const create = useCreateUser();
  const [username, setUsername] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [teamId, setTeamId] = useState("");
  const [role, setRole] = useState<TeamRole>("viewer");
  const [admin, setAdmin] = useState(false);
  const invalid = username.trim().length < 3;

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (invalid) return;
    create.mutate(
      { username: username.trim(), display_name: displayName.trim(), is_platform_admin: admin, ...(teamId ? { team_id: teamId, role } : {}) },
      { onSuccess: (r) => { setUsername(""); setDisplayName(""); setTeamId(""); setAdmin(false); onCreated(r.user.username, r.setup_link); } },
    );
  };

  return (
    <section className="form-section" aria-labelledby="new-user-title">
      <h2 id="new-user-title">New user</h2>
      <p className="form-section__desc">You get a one-time setup link to send them. They set their own password.</p>
      <form className="inline-form" onSubmit={submit} noValidate>
        <Field label="Username" hint="At least 3 characters.">{(a) => <TextInput {...a} mono value={username} onChange={(e) => setUsername(e.target.value)} autoComplete="off" />}</Field>
        <Field label="Display name">{(a) => <TextInput {...a} value={displayName} onChange={(e) => setDisplayName(e.target.value)} autoComplete="off" />}</Field>
        <Field label="Team">
          {(a) => (
            <Select {...a} value={teamId} onChange={(e) => setTeamId(e.target.value)}>
              <option value="">No team yet</option>
              {(teams.data?.items ?? []).filter((t) => t.status === "active").map((t) => (
                <option key={t.id} value={t.id}>{t.name}</option>
              ))}
            </Select>
          )}
        </Field>
        <Field label="Role">
          {(a) => (
            <Select {...a} value={role} disabled={!teamId} onChange={(e) => setRole(e.target.value as TeamRole)}>
              {(["viewer", "editor", "owner"] as TeamRole[]).map((r) => (
                <option key={r} value={r}>{ROLE_LABEL[r]}</option>
              ))}
            </Select>
          )}
        </Field>
        <Checkbox label="Platform administrator" checked={admin} onChange={(e) => setAdmin(e.target.checked)} />
        <Button type="submit" variant="primary" icon={Plus} loading={create.isPending} disabled={invalid}>Create user</Button>
      </form>
      {create.error ? <Problem error={create.error} /> : null}
    </section>
  );
}

function DisableUser({ user, onClose }: { user: User | null; onClose: () => void }) {
  const toast = useToast();
  const patch = usePatchUser();
  const keys = useUserKeys(user?.id ?? null);
  return (
    <ConfirmDialog
      open={user !== null}
      onClose={onClose}
      title={`Disable ${user?.username ?? ""}?`}
      confirmLabel="Disable and revoke keys"
      destructive
      pending={patch.isPending}
      error={patch.error ? <Problem error={patch.error} /> : null}
      onConfirm={() => {
        if (!user) return;
        patch.mutate({ id: user.id, status: "disabled" }, { onSuccess: () => { toast({ tone: "ok", title: `Disabled ${user.username}` }); onClose(); } });
      }}
    >
      <p>{user?.username} is signed out and cannot sign in again until you enable them.</p>
      {user ? <KeysToRevoke keys={keys.data?.items} loading={keys.isPending} failed={keys.isError} /> : null}
    </ConfirmDialog>
  );
}

/** Every account: add, disable (after listing the keys that stop working), enable, and re-issue a setup link. */
export function UsersAdmin() {
  const users = useUsers();
  const patch = usePatchUser();
  const reissue = useReissueSetupLink();
  const toast = useToast();
  const [disabling, setDisabling] = useState<User | null>(null);
  const [shown, setShown] = useState<{ username: string; link: SetupLink } | null>(null);
  const items = users.data?.items ?? [];

  return (
    <div className="page-pad admin">
      <header className="page-head"><h1>Admin</h1></header>
      <AdminNav />
      <NewUser onCreated={(username, link) => setShown({ username, link })} />

      {users.isError && !users.data ? (
        <ErrorState error={users.error} onRetry={() => void users.refetch()} />
      ) : (
        <div className="panel">
          <table className="rc-table">
            <thead>
              <tr>
                <th>Username</th>
                <th>Name</th>
                <th>Teams</th>
                <th>Status</th>
                <th className="rc-col-tight"><span className="sr-only">Actions</span></th>
              </tr>
            </thead>
            <tbody>
              {!users.data ? (
                <SkeletonRows rows={3} cols={[110, 130, 180, 80, 60]} />
              ) : (
                items.map((u) => (
                  <tr key={u.id}>
                    <td><span className="mono">{u.username}</span> {u.is_platform_admin ? <Badge tone="accent">admin</Badge> : null}</td>
                    <td>{u.display_name || <span className="muted">—</span>}</td>
                    <td>
                      {u.memberships.length ? u.memberships.map((m) => (
                        <span key={m.team_id} className="account-team">{m.team_name} <Badge>{ROLE_LABEL[m.role]}</Badge></span>
                      )) : <span className="muted">none</span>}
                    </td>
                    <td>
                      {u.status === "disabled" ? <Badge tone="warn">disabled</Badge> : u.setup_pending ? <Badge tone="muted">setup pending</Badge> : <Badge tone="ok">active</Badge>}
                    </td>
                    <td className="rc-col-tight nowrap">
                      {u.setup_pending ? (
                        <IconButton
                          icon={Link2}
                          label={`New setup link for ${u.username}`}
                          onClick={() => reissue.mutate({ id: u.id }, { onSuccess: (link) => setShown({ username: u.username, link }) })}
                        />
                      ) : null}
                      {u.status === "disabled" ? (
                        <IconButton
                          icon={UserCheck}
                          label={`Enable ${u.username}`}
                          onClick={() => patch.mutate({ id: u.id, status: "active" }, { onSuccess: () => toast({ tone: "ok", title: `Enabled ${u.username}` }) })}
                        />
                      ) : (
                        <IconButton icon={UserX} label={`Disable ${u.username}`} onClick={() => { patch.reset(); setDisabling(u); }} />
                      )}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      )}
      {patch.error && !disabling ? <Problem error={patch.error} /> : null}
      {reissue.error ? <Problem error={reissue.error} /> : null}

      <DisableUser user={disabling} onClose={() => setDisabling(null)} />
      <SetupLinkDialog username={shown?.username ?? ""} link={shown?.link ?? null} onClose={() => setShown(null)} />
    </div>
  );
}
