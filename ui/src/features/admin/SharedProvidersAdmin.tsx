import { Plus } from "lucide-react";
import { ApiError } from "../../api/client";
import { useSetProviderEnabled, useSharedProviders, useTeams } from "../../api/hooks";
import { ButtonLink } from "../../components/Button";
import { Checkbox } from "../../components/Field";
import { EmptyState, ErrorState, SkeletonRows } from "../../components/States";
import { Badge } from "../../components/Status";
import { nextStep } from "../../lib/errors";
import { KIND_LABEL } from "../providers/model";
import { AdminNav } from "./AdminNav";

/** Providers every team can be given: publish one, then choose the teams that may select it. */
export function SharedProvidersAdmin() {
  const providers = useSharedProviders();
  const teams = useTeams(true);
  const toggle = useSetProviderEnabled();
  const columns = (teams.data?.items ?? []).filter((t) => t.status === "active");
  const items = providers.data?.items ?? [];
  const failure = toggle.error instanceof ApiError ? toggle.error : null;

  return (
    <div className="page-pad admin">
      <header className="page-head">
        <h1>Admin</h1>
        <span className="page-head__spacer" />
        <ButtonLink to="/admin/shared-providers/new" variant="primary" icon={Plus}>Publish a provider</ButtonLink>
      </header>
      <AdminNav />
      <p className="form-section__desc">
        Teams see a shared provider by name and model only, never its address or credentials. A team can select it once you enable it for the team.
      </p>

      {providers.isError && !providers.data ? (
        <ErrorState error={providers.error} onRetry={() => void providers.refetch()} />
      ) : providers.data && items.length === 0 ? (
        <EmptyState title="No shared providers">
          <p>Publish an embedder, parser or store here, then enable it for the teams that need it.</p>
        </EmptyState>
      ) : (
        <div className="panel">
          <table className="rc-table" aria-label="Shared providers by team">
            <thead>
              <tr>
                <th>Provider</th>
                <th>Kind</th>
                {columns.map((t) => (
                  <th key={t.id} scope="col">{t.name}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {!providers.data || !teams.data ? (
                <SkeletonRows rows={3} cols={[140, 90, 80, 80]} />
              ) : (
                items.map((p) => (
                  <tr key={p.id}>
                    <th scope="row">
                      <span className="mono">{p.name}</span> <Badge>{p.type}</Badge>
                    </th>
                    <td>{KIND_LABEL[p.kind].one}</td>
                    {columns.map((t) => (
                      <td key={t.id}>
                        <Checkbox
                          aria-label={`Enable ${p.name} for ${t.name}`}
                          checked={p.enabled_team_ids.includes(t.id)}
                          disabled={toggle.isPending}
                          onChange={(e) => toggle.mutate({ providerId: p.id, teamId: t.id, enabled: e.target.checked })}
                        />
                      </td>
                    ))}
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      )}
      {failure ? (
        <div className="form-error" role="alert">
          <strong>{failure.message}</strong>
          {nextStep(failure) ? <p>{nextStep(failure)}</p> : null}
        </div>
      ) : null}
    </div>
  );
}
