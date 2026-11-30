import { Archive, ArchiveRestore, Pencil, Plus } from "lucide-react";
import { useState, type FormEvent } from "react";
import { ApiError } from "../../api/client";
import { useCreateTeam, usePatchTeam, useTeams } from "../../api/hooks";
import type { Team, TeamRole } from "../../api/types";
import { Button, IconButton } from "../../components/Button";
import { ConfirmDialog, Dialog } from "../../components/Dialog";
import { Checkbox, Field, Select, TextInput } from "../../components/Field";
import { ErrorState, SkeletonRows } from "../../components/States";
import { Badge } from "../../components/Status";
import { nextStep } from "../../lib/errors";
import { useToast } from "../../lib/toast";
import { ROLE_LABEL } from "../auth/capabilities";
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

function EditTeam({ team, onClose }: { team: Team; onClose: () => void }) {
  const patch = usePatchTeam();
  const toast = useToast();
  const [name, setName] = useState(team.name);
  const [slug, setSlug] = useState(team.slug);
  const [group, setGroup] = useState(team.external_group ?? "");
  const [role, setRole] = useState<TeamRole | "">(team.external_default_role ?? "");
  const [allowOwner, setAllowOwner] = useState(team.external_allow_owner);
  const roles: TeamRole[] = allowOwner ? ["viewer", "editor", "owner"] : ["viewer", "editor"];

  const save = () =>
    patch.mutate(
      { id: team.id, name, slug, external_group: group.trim() || null, external_default_role: group.trim() ? role || "viewer" : null, external_allow_owner: allowOwner },
      { onSuccess: () => { toast({ tone: "ok", title: `Saved ${name}` }); onClose(); } },
    );

  return (
    <Dialog
      open
      onClose={onClose}
      title={`Edit ${team.name}`}
      footer={
        <>
          <Button onClick={onClose}>Cancel</Button>
          <Button variant="primary" loading={patch.isPending} disabled={!name.trim() || !slug.trim()} onClick={save}>Save</Button>
        </>
      }
    >
      <div className="stack-form">
        <Field label="Name">{(a) => <TextInput {...a} value={name} onChange={(e) => setName(e.target.value)} />}</Field>
        <Field label="Slug" hint="Used in key names and links.">{(a) => <TextInput {...a} mono value={slug} onChange={(e) => setSlug(e.target.value)} />}</Field>
        <Field label="Identity provider group" hint="Members of this group get access. Leave empty to manage members by hand.">
          {(a) => <TextInput {...a} mono value={group} onChange={(e) => setGroup(e.target.value)} autoComplete="off" />}
        </Field>
        <Field label="Role for that group">
          {(a) => (
            <Select {...a} value={role || "viewer"} disabled={!group.trim()} onChange={(e) => setRole(e.target.value as TeamRole)}>
              {roles.map((r) => (
                <option key={r} value={r}>{ROLE_LABEL[r]}</option>
              ))}
            </Select>
          )}
        </Field>
        <Checkbox
          checked={allowOwner}
          disabled={!group.trim()}
          onChange={(e) => {
            setAllowOwner(e.target.checked);
            if (!e.target.checked && role === "owner") setRole("editor");
          }}
          label="Let this group make people owners. Without it, a group mapped to owner gives editor."
        />
      </div>
      {patch.error ? <Problem error={patch.error} /> : null}
    </Dialog>
  );
}

/** Every team: create, rename, map to an identity provider group, archive. */
export function TeamsAdmin() {
  const teams = useTeams(true);
  const create = useCreateTeam();
  const patch = usePatchTeam();
  const toast = useToast();
  const [name, setName] = useState("");
  const [editing, setEditing] = useState<Team | null>(null);
  const [archiving, setArchiving] = useState<Team | null>(null);
  const items = teams.data?.items ?? [];

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!name.trim()) return;
    create.mutate({ name: name.trim() }, { onSuccess: (t) => { setName(""); toast({ tone: "ok", title: `Created ${t.name}` }); } });
  };

  return (
    <div className="page-pad admin">
      <header className="page-head"><h1>Admin</h1></header>
      <AdminNav />

      <section className="form-section" aria-labelledby="new-team-title">
        <h2 id="new-team-title">New team</h2>
        <form className="inline-form" onSubmit={submit} noValidate>
          <Field label="Name">{(a) => <TextInput {...a} value={name} onChange={(e) => setName(e.target.value)} autoComplete="off" />}</Field>
          <Button type="submit" variant="primary" icon={Plus} loading={create.isPending} disabled={!name.trim()}>Create team</Button>
        </form>
        {create.error ? <Problem error={create.error} /> : null}
      </section>

      {teams.isError && !teams.data ? (
        <ErrorState error={teams.error} onRetry={() => void teams.refetch()} />
      ) : (
        <div className="panel">
          <table className="rc-table">
            <thead>
              <tr>
                <th>Team</th>
                <th>Slug</th>
                <th>Status</th>
                <th>Identity provider group</th>
                <th className="rc-col-tight"><span className="sr-only">Actions</span></th>
              </tr>
            </thead>
            <tbody>
              {!teams.data ? (
                <SkeletonRows rows={3} cols={[140, 100, 70, 160, 60]} />
              ) : (
                items.map((t) => (
                  <tr key={t.id}>
                    <td>{t.name}</td>
                    <td className="mono">{t.slug}</td>
                    <td>{t.status === "archived" ? <Badge tone="warn">archived</Badge> : <Badge tone="ok">active</Badge>}</td>
                    <td>
                      {t.external_group ? (
                        <><span className="mono">{t.external_group}</span> <span className="muted">as {t.external_default_role}</span></>
                      ) : (
                        <span className="muted">none</span>
                      )}
                    </td>
                    <td className="rc-col-tight nowrap">
                      <IconButton icon={Pencil} label={`Edit ${t.name}`} onClick={() => { patch.reset(); setEditing(t); }} />
                      {t.status === "archived" ? (
                        <IconButton
                          icon={ArchiveRestore}
                          label={`Unarchive ${t.name}`}
                          onClick={() => patch.mutate({ id: t.id, status: "active" }, { onSuccess: () => toast({ tone: "ok", title: `${t.name} is active again` }) })}
                        />
                      ) : (
                        <IconButton icon={Archive} label={`Archive ${t.name}`} onClick={() => { patch.reset(); setArchiving(t); }} />
                      )}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      )}

      {editing ? <EditTeam team={editing} onClose={() => setEditing(null)} /> : null}

      <ConfirmDialog
        open={archiving !== null}
        onClose={() => setArchiving(null)}
        title={`Archive ${archiving?.name ?? ""}?`}
        confirmLabel="Archive"
        destructive
        pending={patch.isPending}
        error={patch.error ? <Problem error={patch.error} /> : null}
        onConfirm={() => {
          if (!archiving) return;
          patch.mutate({ id: archiving.id, status: "archived" }, { onSuccess: () => { toast({ tone: "ok", title: `Archived ${archiving.name}` }); setArchiving(null); } });
        }}
      >
        <p>Nobody can open {archiving?.name} while it is archived. Its corpora, documents and keys are kept, and you can unarchive it at any time.</p>
      </ConfirmDialog>
    </div>
  );
}
