import type { ApiKey } from "../../api/types";
import { absoluteTime } from "../../lib/format";

/** The keys that stop working when a person is removed or disabled, listed before they are. */
export function KeysToRevoke({ keys, loading, failed }: { keys: ApiKey[] | undefined; loading: boolean; failed: boolean }) {
  if (loading) return <p className="muted" role="status">Looking up their keys…</p>;
  if (failed || !keys) return <p className="muted" role="status">Their keys could not be listed. Any they hold will still be revoked.</p>;
  if (keys.length === 0) return <p className="muted" role="status">They hold no keys that would be revoked.</p>;
  return (
    <>
      <p>These {keys.length === 1 ? "key" : `${keys.length} keys`} will be revoked:</p>
      <ul className="keys-to-revoke">
        {keys.map((k) => (
          <li key={k.id}>
            <span className="mono">{k.name}</span> in {k.team_name}, {k.scope}, expires {absoluteTime(k.expires_at)}
          </li>
        ))}
      </ul>
    </>
  );
}
