import { Building2, Lock, RotateCw, ShieldOff, UserRoundX } from "lucide-react";
import type { ReactNode } from "react";
import type { Me } from "../../api/types";
import { Button } from "../../components/Button";
import { ROLE_LABEL, type Role } from "./capabilities";
import { useSignOut } from "./useSignOut";
import type { TeamRef } from "./workspaceContext";

function Card({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="auth-layout">
      <div className="auth-card">
        <div className="auth-mark">
          <svg viewBox="0 0 32 32" width="28" height="28" aria-hidden>
            <rect x="7" y="8" width="4" height="16" fill="var(--accent)" />
            <rect x="14" y="8" width="11" height="4" fill="var(--ok)" />
            <rect x="14" y="14" width="8" height="4" fill="var(--num)" />
            <rect x="14" y="20" width="11" height="4" fill="var(--warn)" />
          </svg>
          <span className="auth-mark__name">RAGCentre</span>
        </div>
        <h1>{title}</h1>
        {children}
      </div>
    </div>
  );
}

export function GateLoading() {
  return (
    <div className="auth-layout">
      <div className="auth-card">
        <p className="auth-loading" role="status">
          <span className="rc-spinner" aria-hidden /> Checking your session…
        </p>
      </div>
    </div>
  );
}

/** The server did not answer while the app was finding out who is signed in. */
export function Unreachable({ onRetry }: { onRetry: () => void }) {
  return (
    <Card title="Can't reach RAGCentre">
      <p className="auth-card__lead">The server did not answer. Check that it is running, then try again.</p>
      <div className="auth-actions">
        <Button variant="primary" icon={RotateCw} onClick={onRetry}>
          Retry
        </Button>
      </div>
    </Card>
  );
}

function SignOut() {
  const { signOut, pending } = useSignOut();
  return (
    <Button variant="ghost" loading={pending} onClick={signOut}>
      Sign out
    </Button>
  );
}

/** Signed in, in no team yet. */
export function AccessPending({ me, onCheck }: { me: Me; onCheck: () => void }) {
  return (
    <Card title="Waiting for access">
      <p className="auth-card__lead">
        You are signed in as <strong className="mono">{me.username}</strong>, but you are not in any team yet. Ask the owner of a team, or your platform
        administrator, to add you by that username.
      </p>
      <div className="auth-actions">
        <Button variant="primary" icon={Lock} onClick={onCheck}>
          Check access
        </Button>
        <SignOut />
      </div>
      <p className="auth-card__hint">Once you are added, this page opens your team by itself when you check again.</p>
    </Card>
  );
}

/** A platform administrator on a server with no team: the one state where there is nothing to choose. */
export function NoTeams({ me }: { me: Me }) {
  return (
    <Card title="No teams yet">
      <p className="auth-card__lead">
        You are signed in as <strong className="mono">{me.username}</strong>. Corpora, providers and members all belong to a team, and this server has none.
        Create the first one from the server's shell:
      </p>
      <pre className="auth-command">
        <code>ragcentre team create "Team name"</code>
      </pre>
      <div className="auth-actions">
        <SignOut />
      </div>
    </Card>
  );
}

/** Signed in, and in more than one team with none chosen for this tab. */
export function ChooseTeam({ me, teams, onChoose }: { me: Me; teams: TeamRef[]; onChoose: (teamId: string) => void }) {
  const roleIn = (teamId: string): Role => (me.is_platform_admin ? "platform_admin" : (me.memberships.find((m) => m.team_id === teamId)?.role ?? "viewer"));
  return (
    <Card title="Choose a team">
      <p className="auth-card__lead">
        You are in {teams.length} teams. Pick the one to work in. Each browser tab keeps its own choice, and you can change it any time from the header.
      </p>
      <ul className="team-pick">
        {teams.map((t) => (
          <li key={t.id}>
            <button type="button" className="team-pick__item" onClick={() => onChoose(t.id)}>
              <Building2 size={16} strokeWidth={1.75} aria-hidden />
              <span className="team-pick__name">{t.name}</span>
              <span className="team-pick__role">{t.archived ? "Archived" : ROLE_LABEL[roleIn(t.id)]}</span>
            </button>
          </li>
        ))}
      </ul>
      <div className="auth-actions">
        <SignOut />
      </div>
    </Card>
  );
}

/** A signed-in person whose account an administrator disabled. Only someone with a session ever sees this. */
export function AccountDisabled() {
  return (
    <Card title="This account is disabled">
      <p className="auth-card__lead">An administrator turned this account off, so it can no longer open RAGCentre. Ask an administrator to turn it back on.</p>
      <div className="auth-actions">
        <SignOut />
      </div>
      <p className="auth-card__hint">
        <ShieldOff size={12} aria-hidden /> Your sessions and keys stay off until then.
      </p>
    </Card>
  );
}

/** The team the tab acts in was archived: its members cannot use it, and nothing in it is shown. */
export function ArchivedTeam({ team, others, onChoose, onCheck }: { team: TeamRef; others: TeamRef[]; onChoose: (teamId: string) => void; onCheck: () => void }) {
  return (
    <div className="page-pad narrow-page">
      <div className="rc-empty team-state" role="status">
        <UserRoundX size={20} strokeWidth={1.5} aria-hidden className="rc-empty__icon" />
        <h2>{team.name} is archived</h2>
        <div className="rc-empty__body">
          <p>Members cannot use an archived team, so its corpora and keys are closed. A platform administrator can unarchive it.</p>
          {others.length ? <p>Your other teams:</p> : null}
        </div>
        {others.length ? (
          <ul className="team-pick">
            {others.map((t) => (
              <li key={t.id}>
                <button type="button" className="team-pick__item" onClick={() => onChoose(t.id)}>
                  <Building2 size={16} strokeWidth={1.75} aria-hidden />
                  <span className="team-pick__name">{t.name}</span>
                </button>
              </li>
            ))}
          </ul>
        ) : null}
        <div className="rc-empty__action">
          <Button onClick={onCheck}>Check again</Button>
        </div>
      </div>
    </div>
  );
}

/** Shown for the moment between opening something of another team and acting in that team. */
export function TeamSwitching() {
  return (
    <p className="auth-loading page-pad" role="status">
      <span className="rc-spinner" aria-hidden /> Switching team…
    </p>
  );
}
