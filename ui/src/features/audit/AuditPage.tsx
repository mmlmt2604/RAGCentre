import { ScrollText } from "lucide-react";
import { useState } from "react";
import { useAudit } from "../../api/hooks";
import { Checkbox, Field, Select, TextInput } from "../../components/Field";
import { EmptyState, ErrorState, SkeletonRows } from "../../components/States";
import { Badge } from "../../components/Status";
import { Time } from "../../components/Time";
import { useWorkspace } from "../auth/workspaceContext";

const ACTORS = ["", "session", "key", "anonymous"] as const;

/** What happened in the team, newest first. Platform administrators can widen it to every team. */
export function AuditPage() {
  const { active, role } = useWorkspace();
  const [everyTeam, setEveryTeam] = useState(false);
  const [actor, setActor] = useState<(typeof ACTORS)[number]>("");
  const [action, setAction] = useState("");
  const audit = useAudit(everyTeam ? null : active.id, { action: action || undefined, actor_kind: actor || undefined });
  const items = audit.data?.items ?? [];

  return (
    <div className="page-pad">
      <header className="page-head">
        <div>
          <h1>Audit</h1>
          <p className="page-head__sub">
            {everyTeam ? "Every team, including calls refused before a team was known." : `Changes and refused calls in ${active.name}.`} Queries and their text are never recorded.
          </p>
        </div>
      </header>

      <div className="inline-form">
        <Field label="Actor">
          {(a) => (
            <Select {...a} value={actor} onChange={(e) => setActor(e.target.value as (typeof ACTORS)[number])}>
              {ACTORS.map((k) => (
                <option key={k} value={k}>{k || "Anyone"}</option>
              ))}
            </Select>
          )}
        </Field>
        <Field label="Action" hint="For example key.create or membership.remove.">
          {(a) => <TextInput {...a} mono value={action} onChange={(e) => setAction(e.target.value.trim())} autoComplete="off" />}
        </Field>
        {role === "platform_admin" ? (
          <Checkbox label="Every team" checked={everyTeam} onChange={(e) => setEveryTeam(e.target.checked)} />
        ) : null}
      </div>

      {audit.isError && !audit.data ? (
        <ErrorState error={audit.error} onRetry={() => void audit.refetch()} />
      ) : audit.data && items.length === 0 ? (
        <EmptyState icon={ScrollText} title="Nothing recorded">
          <p>No event matches. Changes to members, keys and providers, and refused calls, appear here.</p>
        </EmptyState>
      ) : (
        <div className="panel">
          <table className="rc-table">
            <thead>
              <tr>
                <th>When</th>
                <th>Action</th>
                <th>Outcome</th>
                <th>Actor</th>
                <th>Target</th>
              </tr>
            </thead>
            <tbody>
              {!audit.data ? (
                <SkeletonRows rows={5} cols={[80, 140, 70, 110, 140]} />
              ) : (
                items.map((e) => (
                  <tr key={e.id}>
                    <td className="muted nowrap"><Time iso={e.at} compact /></td>
                    <td className="mono">{e.action}</td>
                    <td><Badge tone={e.outcome === "ok" ? "ok" : "warn"}>{e.outcome}</Badge></td>
                    <td>
                      {e.actor_kind}
                      {e.actor_id ? <span className="mono muted"> {e.actor_id.slice(0, 8)}</span> : null}
                      {e.key_scope ? <span className="muted"> ({e.key_scope})</span> : null}
                    </td>
                    <td className="mono">{e.target_type ? `${e.target_type} ${e.target_id?.slice(0, 8) ?? ""}` : <span className="muted">—</span>}</td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
