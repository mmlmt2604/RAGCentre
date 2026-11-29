import { KeyRound, Plus, Trash2 } from "lucide-react";
import { useState, type FormEvent } from "react";
import { ApiError } from "../../api/client";
import { useCreateKey, useKeys, useRevokeKey } from "../../api/hooks";
import type { ApiKey, ApiKeyCreated, KeyScope } from "../../api/types";
import { Button, IconButton } from "../../components/Button";
import { CodeBlock } from "../../components/Code";
import { ConfirmDialog, Dialog } from "../../components/Dialog";
import { Field, Select, TextInput } from "../../components/Field";
import { EmptyState, ErrorState, SkeletonRows } from "../../components/States";
import { Badge } from "../../components/Status";
import { Time } from "../../components/Time";
import { nextStep } from "../../lib/errors";
import { useToast } from "../../lib/toast";
import { absoluteTime } from "../../lib/format";
import { IfCan } from "../auth/IfCan";
import { useWorkspace } from "../auth/workspaceContext";

const SCOPE_LABEL: Record<KeyScope, string> = { read: "Read", full: "Full" };
const LIFETIMES = [30, 90, 180, 365];

function Problem({ error }: { error: unknown }) {
  const api = error instanceof ApiError ? error : null;
  return (
    <div className="form-error" role="alert">
      <strong>{api?.message ?? String(error)}</strong>
      {nextStep(error) ? <p>{nextStep(error)}</p> : null}
    </div>
  );
}

const inDays = (days: number) => new Date(Date.now() + days * 86_400_000).toISOString();

function NewKey({ onCreated }: { onCreated: (key: ApiKeyCreated) => void }) {
  const { active, role } = useWorkspace();
  const create = useCreateKey();
  const [purpose, setPurpose] = useState("");
  const [scope, setScope] = useState<KeyScope>("read");
  const [days, setDays] = useState(90);
  const scopes: KeyScope[] = role === "viewer" ? ["read"] : ["read", "full"];
  const name = `${active.slug}-${purpose.trim()}`;
  const invalid = purpose.trim().length === 0;

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (invalid) return;
    create.mutate({ name, scope, expires_at: inDays(days) }, { onSuccess: (key) => { setPurpose(""); onCreated(key); } });
  };

  return (
    <section className="form-section" aria-labelledby="new-key-title">
      <h2 id="new-key-title">New key for {active.name}</h2>
      <p className="form-section__desc">
        A key opens {active.name} only. It can never do more than you can in this team, and it stops working when you leave it.
      </p>
      <form className="inline-form" onSubmit={submit} noValidate>
        <Field label="Purpose" hint={`Named ${active.slug}-${purpose.trim() || "<purpose>"}.`}>
          {(a) => <TextInput {...a} mono value={purpose} onChange={(e) => setPurpose(e.target.value)} autoComplete="off" placeholder="ci" />}
        </Field>
        <Field label="Scope">
          {(a) => (
            <Select {...a} value={scope} onChange={(e) => setScope(e.target.value as KeyScope)}>
              {scopes.map((s) => (
                <option key={s} value={s}>{SCOPE_LABEL[s]}</option>
              ))}
            </Select>
          )}
        </Field>
        <Field label="Expires">
          {(a) => (
            <Select {...a} value={days} onChange={(e) => setDays(Number(e.target.value))}>
              {LIFETIMES.map((d) => (
                <option key={d} value={d}>{`in ${d} days`}</option>
              ))}
            </Select>
          )}
        </Field>
        <Button type="submit" variant="primary" icon={Plus} loading={create.isPending} disabled={invalid}>Create key</Button>
      </form>
      {create.error ? <Problem error={create.error} /> : null}
    </section>
  );
}

function KeyFacts({ k }: { k: ApiKey }) {
  return (
    <dl className="facts-list">
      <div><dt>Team</dt><dd>{k.team_name} <span className="mono muted">{k.team_slug}</span></dd></div>
      <div><dt>Scope</dt><dd>{SCOPE_LABEL[k.scope]}</dd></div>
      <div><dt>Created by</dt><dd className="mono">{k.creator_username}</dd></div>
      <div><dt>Expires</dt><dd>{absoluteTime(k.expires_at)}</dd></div>
    </dl>
  );
}

/** The team's keys: who made each, what it can do and when it stops. */
export function KeysPage() {
  const { active, can } = useWorkspace();
  const toast = useToast();
  const keys = useKeys();
  const revoke = useRevokeKey();
  const [created, setCreated] = useState<ApiKeyCreated | null>(null);
  const [revoking, setRevoking] = useState<ApiKey | null>(null);
  const items = keys.data?.items ?? [];
  const everyKey = can("keys:manage");

  return (
    <div className="page-pad narrow-page">
      <header className="page-head">
        <div>
          <h1>Keys</h1>
          <p className="page-head__sub">
            {everyKey ? `Every key that opens ${active.name}.` : `Your keys for ${active.name}.`} A key is shown once, when it is created.
          </p>
        </div>
      </header>

      <NewKey onCreated={setCreated} />

      {keys.isError && !keys.data ? (
        <ErrorState error={keys.error} onRetry={() => void keys.refetch()} />
      ) : keys.data && items.length === 0 ? (
        <EmptyState icon={KeyRound} title="No keys yet">
          <p>Create one above to call the API from a script.</p>
        </EmptyState>
      ) : (
        <div className="panel">
          <table className="rc-table">
            <thead>
              <tr>
                <th>Name</th>
                <th>Team</th>
                <th>Scope</th>
                <th>Created by</th>
                <th>Expires</th>
                <th>Last used</th>
                <th className="rc-col-tight"><span className="sr-only">Revoke</span></th>
              </tr>
            </thead>
            <tbody>
              {!keys.data ? (
                <SkeletonRows rows={3} cols={[120, 110, 60, 100, 90, 80, 40]} />
              ) : (
                items.map((k) => (
                  <tr key={k.id}>
                    <td className="mono">{k.name}</td>
                    <td>{k.team_name} <span className="mono muted">{k.team_slug}</span></td>
                    <td><Badge tone={k.scope === "full" ? "accent" : "muted"}>{SCOPE_LABEL[k.scope]}</Badge></td>
                    <td className="mono">{k.creator_username}</td>
                    <td className="muted nowrap" title={absoluteTime(k.expires_at)}><Time iso={k.expires_at} compact /></td>
                    <td className="muted nowrap">{k.last_used_at ? <Time iso={k.last_used_at} compact /> : "never"}</td>
                    <td className="rc-col-tight">
                      <IfCan capability="keys:own">
                        <IconButton icon={Trash2} label={`Revoke ${k.name}`} onClick={() => { revoke.reset(); setRevoking(k); }} />
                      </IfCan>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      )}

      <Dialog open={created !== null} onClose={() => setCreated(null)} title="Key created" footer={<Button variant="primary" onClick={() => setCreated(null)}>Done</Button>}>
        {created ? (
          <>
            <p>Copy this key now. It is not shown again.</p>
            <CodeBlock code={created.key} label={created.name} copyLabel />
            <KeyFacts k={created} />
          </>
        ) : null}
      </Dialog>

      <ConfirmDialog
        open={revoking !== null}
        onClose={() => setRevoking(null)}
        title={`Revoke ${revoking?.name ?? ""}?`}
        confirmLabel="Revoke"
        destructive
        pending={revoke.isPending}
        error={revoke.error ? <Problem error={revoke.error} /> : null}
        onConfirm={() => {
          if (!revoking) return;
          revoke.mutate(revoking.id, {
            onSuccess: () => {
              toast({ tone: "ok", title: `Revoked ${revoking.name}` });
              setRevoking(null);
            },
          });
        }}
      >
        {revoking ? (
          <>
            <p>Anything using this key is refused from now on. This cannot be undone.</p>
            <KeyFacts k={revoking} />
          </>
        ) : null}
      </ConfirmDialog>
    </div>
  );
}
