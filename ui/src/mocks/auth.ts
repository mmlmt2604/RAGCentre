// Mock accounts, sessions, teams and roles: the behaviour of the backend's accounts service, auth, teams
// and policy layers, close enough for the UI's login, setup-link, team and members screens.
import type { Me, Member, MemberCandidate, SetupLinkInfo, Team, TeamRole, WhoAmI } from "../api/types";
import { uuidFrom } from "./hash";
import { MockError } from "./providers";
import { MOCK_TEAM_ID, now, type MockState, type SetupLinkRec, type TeamRec, type UserRec } from "./store";

export const MOCK_CSRF = "mock-csrf";
export const MIN_PASSWORD_LENGTH = 15;

export function authRequired(state: MockState): boolean {
  return state.users.length > 0;
}

export function authConfig(state: MockState) {
  const has = authRequired(state);
  return {
    auth_required: has,
    setup_required: !has,
    login_available: has,
    setup_allowed: true, // the mock always simulates a loopback bind
    sso_enabled: state.sso,
    local_login_enabled: true,
  };
}

export const slugOf = (name: string) =>
  name.trim().toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "") || "team";

export function userById(state: MockState, id: string | null): UserRec | undefined {
  return id ? state.users.find((u) => u.id === id) : undefined;
}

/** The signed-in user, or why there is none. A session the server knows but will not honour says so. */
export function sessionUser(state: MockState): UserRec | MockError {
  if (state.sessionUserId === null) return new MockError(401, "unauthorized", "Authentication required. Send 'Authorization: Bearer <key>' or sign in.");
  const user = userById(state, state.sessionUserId);
  if (state.sessionProblem === "expired") return new MockError(401, "session_expired", "Your session ended. Sign in again.");
  if (!user || state.sessionProblem === "disabled" || user.status === "disabled")
    return new MockError(401, "user_disabled", "This account is disabled. Ask an administrator.");
  return user;
}

export function requireSession(state: MockState): UserRec {
  const user = sessionUser(state);
  if (user instanceof MockError) throw user;
  return user;
}

export function memberships(state: MockState, user: UserRec) {
  if (user.is_platform_admin) return [];
  return state.memberships
    .filter((m) => m.user_id === user.id)
    .flatMap((m) => {
      const team = state.teams.find((t) => t.id === m.team_id);
      return team ? [{ team_id: team.id, team_slug: team.slug, team_name: team.name, role: m.role }] : [];
    });
}

export function meOf(state: MockState, user: UserRec): Me {
  return { id: user.id, username: user.username, display_name: user.display_name, is_platform_admin: user.is_platform_admin, memberships: memberships(state, user) };
}

export function whoami(state: MockState): WhoAmI {
  const user = sessionUser(state);
  return user instanceof MockError ? { scope: "none", kind: "none" } : { scope: "full", kind: "session", user: meOf(state, user) };
}

export function teamOut(t: TeamRec): Team {
  return { id: t.id, name: t.name, slug: t.slug, status: t.status, external_group: null, external_default_role: null, external_allow_owner: false, created_at: t.created_at };
}

/** First-run: the first user is a platform administrator and creates the first team. */
export function createAccount(state: MockState, username: string, displayName: string, password: string, teamName: string): UserRec {
  if (state.users.length > 0) throw new MockError(403, "setup_unavailable", "An account already exists; sign in instead.");
  const user: UserRec = { id: uuidFrom(`user:${username}`), username, display_name: displayName, password, is_platform_admin: true, status: "active" };
  state.users.push(user);
  const team: TeamRec = { id: MOCK_TEAM_ID, name: teamName, slug: slugOf(teamName), status: "active", created_at: now() };
  state.teams.push(team);
  state.sessionUserId = user.id;
  state.sessionProblem = null;
  return user;
}

/** A wrong name, a wrong password and a disabled account all answer the same way. */
export function verifyLogin(state: MockState, username: string, password: string): UserRec | null {
  const user = state.users.find((u) => u.username === username.trim().toLowerCase());
  if (!user || user.password !== password || user.status !== "active") return null;
  state.sessionUserId = user.id;
  state.sessionProblem = null;
  return user;
}

// ---------- Setup links ----------

function linkOf(state: MockState, token: string): SetupLinkRec {
  const link = state.setupLinks.find((l) => l.token === token);
  if (!link) throw new MockError(404, "not_found", "This link is not valid.");
  if (link.state !== "valid") throw new MockError(410, "setup_link_expired", "This link has expired or was already used. Ask for a new one.");
  return link;
}

export function setupLinkInfo(state: MockState, token: string): SetupLinkInfo {
  const link = linkOf(state, token);
  const team = state.teams.find((t) => t.id === link.team_id);
  return { username: link.username, team_name: team?.name ?? null, role: link.role };
}

export function redeemSetupLink(state: MockState, token: string, password: string): UserRec {
  const link = linkOf(state, token);
  if (password.length < MIN_PASSWORD_LENGTH) throw new MockError(422, "validation_error", "Invalid request: password: must be at least 15 characters.");
  const user = state.users.find((u) => u.username === link.username);
  if (!user) throw new MockError(404, "not_found", "This link is not valid.");
  user.password = password;
  if (link.team_id && link.role && !state.memberships.some((m) => m.team_id === link.team_id && m.user_id === user.id))
    state.memberships.push({ team_id: link.team_id, user_id: user.id, role: link.role });
  link.state = "used";
  state.sessionUserId = user.id;
  state.sessionProblem = null;
  return user;
}

// ---------- Roles and what they may do ----------

export type Role = TeamRole | "platform_admin";
/** read: see the team's corpora; write: change them; providers: manage the team's providers; members: manage people. */
export type Cap = "read" | "write" | "providers" | "members" | "system";

const CAPS: Record<Role, Cap[]> = {
  viewer: ["read"],
  editor: ["read", "write"],
  owner: ["read", "write", "providers", "members"],
  platform_admin: ["read", "write", "providers", "members", "system"],
};

export function roleIn(state: MockState, user: UserRec, teamId: string): Role | null {
  if (user.is_platform_admin) return "platform_admin";
  return state.memberships.find((m) => m.user_id === user.id && m.team_id === teamId)?.role ?? null;
}

const ARTICLE = (role: string) => (role === "editor" || role === "owner" ? "an" : "a");

/** The team a request may act in. Nothing but the caller's own teams exists as far as a non-member can tell. */
export function authorize(state: MockState, user: UserRec, teamId: string, cap: Cap, action: string): void {
  const role = roleIn(state, user, teamId);
  const team = state.teams.find((t) => t.id === teamId);
  if (!role || !team) throw new MockError(404, "not_found", "That was not found.");
  if (team.status === "archived") throw new MockError(403, "team_archived", `Team ${team.slug} is archived. A platform administrator can unarchive it.`);
  if (!CAPS[role].includes(cap)) {
    const who = cap === "write" ? "Editors and owners" : cap === "system" ? "Platform administrators" : "Owners";
    throw new MockError(403, "forbidden", cap === "system" ? `Only platform administrators can ${action}.` : `You are ${ARTICLE(role)} ${role} in team ${team.slug}. ${who} can ${action}.`);
  }
}

/** The team a collection route acts for, from the `X-RAGCentre-Team-ID` header (an id or a slug). */
export function resolveTeam(state: MockState, user: UserRec, selector: string | null): TeamRec {
  const choices = user.is_platform_admin ? state.teams : state.teams.filter((t) => state.memberships.some((m) => m.user_id === user.id && m.team_id === t.id));
  if (!selector?.trim()) {
    if (!choices.length) throw new MockError(403, "forbidden", "You are not a member of any team yet. Ask a team owner or a platform administrator to add you.");
    throw new MockError(400, "team_required", "Choose a team. Send the X-RAGCentre-Team-ID header with a team id or slug.", { teams: choices.map((t) => ({ id: t.id, slug: t.slug, name: t.name })) });
  }
  const team = state.teams.find((t) => t.id === selector.trim() || t.slug === selector.trim());
  if (!team || !roleIn(state, user, team.id)) throw new MockError(404, "not_found", `Team '${selector.trim()}' was not found.`);
  return team;
}

// ---------- Members ----------

export function membersOf(state: MockState, teamId: string): Member[] {
  return state.memberships
    .filter((m) => m.team_id === teamId)
    .flatMap((m) => {
      const u = userById(state, m.user_id);
      return u ? [{ username: u.username, display_name: u.display_name, role: m.role, sources: ["local" as const], status: u.status, since: now() }] : [];
    })
    .sort((a, b) => a.username.localeCompare(b.username));
}

export function candidates(state: MockState, teamId: string, q: string): MemberCandidate[] {
  const needle = q.trim().toLowerCase();
  if (needle.length < 3) throw new MockError(422, "validation_error", "Type at least 3 characters to search for a person.");
  const inTeam = new Set(state.memberships.filter((m) => m.team_id === teamId).map((m) => m.user_id));
  return state.users
    .filter((u) => !u.is_platform_admin && u.status === "active" && !inTeam.has(u.id) && (u.username.includes(needle) || u.display_name.toLowerCase().includes(needle)))
    .map((u) => ({ username: u.username, display_name: u.display_name }));
}

export function setMember(state: MockState, teamId: string, username: string, role: TeamRole): Member {
  const user = state.users.find((u) => u.username === username && !u.is_platform_admin);
  if (!user) throw new MockError(404, "not_found", `No user named '${username}' was found.`);
  if (user.status !== "active") throw new MockError(409, "conflict", "That account is disabled.");
  const existing = state.memberships.find((m) => m.team_id === teamId && m.user_id === user.id);
  if (existing && existing.role === "owner" && role !== "owner" && owners(state, teamId) === 1)
    throw new MockError(409, "conflict", "A team needs at least one owner. Make someone else an owner first.");
  if (existing) existing.role = role;
  else state.memberships.push({ team_id: teamId, user_id: user.id, role });
  return membersOf(state, teamId).find((m) => m.username === username)!;
}

export function removeMember(state: MockState, teamId: string, username: string): void {
  const user = state.users.find((u) => u.username === username);
  const index = state.memberships.findIndex((m) => m.team_id === teamId && m.user_id === user?.id);
  if (!user || index < 0) throw new MockError(404, "not_found", "That user is not a member of this team.");
  if (state.memberships[index]!.role === "owner" && owners(state, teamId) === 1)
    throw new MockError(409, "conflict", "A team needs at least one owner. Make someone else an owner first.");
  state.memberships.splice(index, 1);
}

const owners = (state: MockState, teamId: string) => state.memberships.filter((m) => m.team_id === teamId && m.role === "owner").length;
