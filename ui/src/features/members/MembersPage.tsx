import { Trash2, UserPlus } from "lucide-react";
import { useState, type SelectHTMLAttributes } from "react";
import { ApiError } from "../../api/client";
import { useKeys, useMemberCandidates, useMembers, usePutMember, useRemoveMember } from "../../api/hooks";
import type { Member, TeamRole } from "../../api/types";
import { Button, IconButton } from "../../components/Button";
import { ConfirmDialog } from "../../components/Dialog";
import { Field, Select, TextInput } from "../../components/Field";
import { EmptyState, ErrorState, SkeletonRows } from "../../components/States";
import { Badge } from "../../components/Status";
import { Time } from "../../components/Time";
import { nextStep } from "../../lib/errors";
import { useToast } from "../../lib/toast";
import { ROLE_LABEL } from "../auth/capabilities";
import { useWorkspace } from "../auth/workspaceContext";
import { KeysToRevoke } from "../keys/KeysToRevoke";

const ROLES: TeamRole[] = ["viewer", "editor", "owner"];

function RoleSelect({ value, onChange, label, ...rest }: Omit<SelectHTMLAttributes<HTMLSelectElement>, "onChange" | "value"> & { value: TeamRole; onChange: (role: TeamRole) => void; label?: string }) {
  return (
    <Select {...rest} aria-label={label} value={value} onChange={(e) => onChange(e.target.value as TeamRole)}>
      {ROLES.map((r) => (
        <option key={r} value={r}>
          {ROLE_LABEL[r]}
        </option>
      ))}
    </Select>
  );
}

function Problem({ error }: { error: unknown }) {
  const api = error instanceof ApiError ? error : null;
  return (
    <div className="form-error" role="alert">
      <strong>{api?.message ?? String(error)}</strong>
      {nextStep(error) ? <p>{nextStep(error)}</p> : null}
    </div>
  );
}

/** Add a person to the team by username. Only a username and display name are ever shown for a stranger. */
function AddMember({ teamId, teamName }: { teamId: string; teamName: string }) {
  const toast = useToast();
  const [term, setTerm] = useState("");
  const [role, setRole] = useState<TeamRole>("viewer");
  const candidates = useMemberCandidates(teamId, term);
  const put = usePutMember(teamId);
  const short = term.trim().length > 0 && term.trim().length < 3;
  const found = candidates.data ?? [];
  return (
    <section className="form-section" aria-labelledby="add-title">
      <h2 id="add-title">Add a person</h2>
      <p className="form-section__desc">Search by username, at least 3 characters. They can use {teamName} the next time they open the page.</p>
      <div className="inline-form">
        <Field label="Username" error={short ? "Type at least 3 characters." : null}>
          {(a) => <TextInput {...a} mono value={term} onChange={(e) => setTerm(e.target.value)} autoComplete="off" />}
        </Field>
        <Field label="Role">{(a) => <RoleSelect {...a} value={role} onChange={setRole} />}</Field>
      </div>
      {put.error ? <Problem error={put.error} /> : null}
      {candidates.isError ? <Problem error={candidates.error} /> : null}
      {term.trim().length >= 3 && candidates.data ? (
        found.length ? (
          <ul className="member-candidates">
            {found.map((c) => (
              <li key={c.username}>
                <span className="mono">{c.username}</span>
                {c.display_name ? <span className="muted">{c.display_name}</span> : null}
                <span className="page-head__spacer" />
                <Button
                  size="sm"
                  icon={UserPlus}
                  loading={put.isPending && put.variables?.username === c.username}
                  onClick={() =>
                    put.mutate(
                      { username: c.username, role },
                      { onSuccess: () => toast({ tone: "ok", title: `Added ${c.username}`, body: `${ROLE_LABEL[role]} in ${teamName}.` }) },
                    )
                  }
                >
                  Add as {ROLE_LABEL[role].toLowerCase()}
                </Button>
              </li>
            ))}
          </ul>
        ) : (
          <p className="muted" role="status">
            No one to add matches "{term.trim()}". People already in the team are not listed.
          </p>
        )
      ) : null}
    </section>
  );
}

/** The team's members: who they are, what they can do, and the ways to change that. */
export function MembersPage() {
  const { active, me } = useWorkspace();
  const toast = useToast();
  const members = useMembers(active.id);
  const put = usePutMember(active.id);
  const remove = useRemoveMember(active.id);
  const teamKeys = useKeys();
  const [removing, setRemoving] = useState<Member | null>(null);
  const [changeError, setChangeError] = useState<unknown>(null);
  const items = members.data?.items ?? [];

  return (
    <div className="page-pad narrow-page">
      <header className="page-head">
        <div>
          <h1>Members</h1>
          <p className="page-head__sub">Who can use {active.name}, and as what. Owners manage this list.</p>
        </div>
      </header>

      {members.isError && !members.data ? (
        <ErrorState error={members.error} onRetry={() => void members.refetch()} />
      ) : members.data && items.length === 0 ? (
        <EmptyState title="No members yet">
          <p>Add a person below.</p>
        </EmptyState>
      ) : (
        <div className="panel">
          <table className="rc-table">
            <thead>
              <tr>
                <th>Username</th>
                <th>Name</th>
                <th>Role</th>
                <th>Since</th>
                <th className="rc-col-tight">
                  <span className="sr-only">Remove</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {!members.data ? (
                <SkeletonRows rows={3} cols={[120, 140, 100, 80, 40]} />
              ) : (
                items.map((m) => (
                  <tr key={m.username}>
                    <td>
                      <span className="mono">{m.username}</span> {m.username === me.username ? <Badge tone="accent">you</Badge> : null}{" "}
                      {m.status === "disabled" ? <Badge tone="warn">disabled</Badge> : null}
                    </td>
                    <td>{m.display_name || <span className="muted">—</span>}</td>
                    <td>
                      <RoleSelect
                        label={`Role of ${m.username}`}
                        value={m.role}
                        disabled={put.isPending || !m.sources.includes("local")}
                        onChange={(role) => {
                          setChangeError(null);
                          put.mutate(
                            { username: m.username, role },
                            {
                              onSuccess: () => toast({ tone: "ok", title: `${m.username} is now ${ROLE_LABEL[role].toLowerCase()}` }),
                              onError: setChangeError,
                            },
                          );
                        }}
                      />
                    </td>
                    <td className="muted nowrap">
                      <Time iso={m.since} compact />
                    </td>
                    <td className="rc-col-tight">
                      {m.sources.includes("local") ? (
                        <IconButton
                          icon={Trash2}
                          label={`Remove ${m.username}`}
                          onClick={() => {
                            remove.reset();
                            setRemoving(m);
                          }}
                        />
                      ) : null}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      )}
      {changeError ? <Problem error={changeError} /> : null}

      <AddMember teamId={active.id} teamName={active.name} />

      <ConfirmDialog
        open={removing !== null}
        onClose={() => setRemoving(null)}
        title={`Remove ${removing?.username ?? ""}?`}
        confirmLabel="Remove"
        destructive
        pending={remove.isPending}
        error={remove.error ? <Problem error={remove.error} /> : null}
        onConfirm={() => {
          if (!removing) return;
          remove.mutate(removing.username, {
            onSuccess: () => {
              toast({ tone: "ok", title: `Removed ${removing.username}`, body: `They lose access to ${active.name}.` });
              setRemoving(null);
            },
          });
        }}
      >
        <p>
          {removing?.username} will no longer be able to open {active.name}. Their account and other teams are not touched.
        </p>
        <KeysToRevoke
          keys={teamKeys.data?.items.filter((k) => k.creator_username === removing?.username)}
          loading={teamKeys.isPending}
          failed={teamKeys.isError}
        />
      </ConfirmDialog>
    </div>
  );
}
