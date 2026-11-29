import { useQueryClient } from "@tanstack/react-query";
import { Fragment, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useLocation } from "react-router";
import { onApiProblem } from "../../api/client";
import { keys, useTeams } from "../../api/hooks";
import { sameScope, scopeKey, setScope, useScope } from "../../api/scope";
import type { Me } from "../../api/types";
import { can as roleCan, type Role } from "./capabilities";
import { AccessPending, ChooseTeam, GateLoading, NoTeams } from "./screens";
import { WorkspaceContext, type TeamRef, type Workspace } from "./workspaceContext";

const storageKey = (userId: string) => `ragcentre.team.${userId}`;

function remembered(userId: string): string | null {
  try {
    return window.sessionStorage.getItem(storageKey(userId));
  } catch {
    return null;
  }
}

function remember(userId: string, teamId: string): void {
  try {
    window.sessionStorage.setItem(storageKey(userId), teamId);
  } catch {
    /* storage unavailable: the choice lasts until the page reloads */
  }
}

/**
 * Who is acting and for which team. It settles the data scope before anything below it renders, so a
 * screen never meets another user's or team's data, and it holds the screens for the states in which
 * there is no team to act in.
 */
export function WorkspaceProvider({ me, children }: { me: Me; children: ReactNode }) {
  const qc = useQueryClient();
  const location = useLocation();
  const admin = me.is_platform_admin;
  const teamList = useTeams(admin);
  const [chosen, setChosen] = useState<string | null>(() => remembered(me.id));
  const [archived, setArchived] = useState<ReadonlySet<string>>(new Set());
  const [notice, setNotice] = useState<string | null>(null);

  const teams = useMemo<TeamRef[]>(() => {
    if (admin) return (teamList.data?.items ?? []).map((t) => ({ id: t.id, slug: t.slug, name: t.name, archived: t.status === "archived" }));
    return me.memberships.map((m) => ({ id: m.team_id, slug: m.team_slug, name: m.team_name, archived: archived.has(m.team_id) }));
  }, [admin, teamList.data, me.memberships, archived]);

  const active = useMemo(() => {
    const picked = teams.find((t) => t.id === chosen);
    if (picked) return picked;
    return teams.length === 1 ? teams[0]! : null;
  }, [teams, chosen]);
  const role: Role | null = admin ? "platform_admin" : (me.memberships.find((m) => m.team_id === active?.id)?.role ?? null);

  // The scope follows who is signed in and which team they act in; it changes before the next render
  // shows anything, and until it has, nothing below renders.
  const desired = { actor: me.id, team: active?.id ?? null };
  useLayoutEffect(() => {
    setScope(desired);
  });
  const scope = useScope();
  const settled = sameScope(scope, desired);

  const activeId = active?.id ?? null;
  const activeRef = useRef(activeId);
  useLayoutEffect(() => {
    activeRef.current = activeId;
  });

  const recheck = useCallback(() => {
    setArchived(new Set());
    void qc.invalidateQueries({ queryKey: keys.me });
    void qc.invalidateQueries({ queryKey: keys.teams });
    void qc.invalidateQueries();
  }, [qc]);

  // The next navigation re-reads who the person is, so a removal or a new role shows without a reload.
  const firstPath = useRef(location.pathname);
  useEffect(() => {
    if (firstPath.current === location.pathname) return;
    firstPath.current = location.pathname;
    void qc.invalidateQueries({ queryKey: keys.me });
  }, [location.pathname, qc]);

  useEffect(
    () =>
      onApiProblem(({ error, team, path }) => {
        // Who is signed in is read by the gate; its own failure must not ask it to read again, or it never stops.
        if (path.startsWith("/auth/")) return;
        if (error.code === "team_archived" && activeRef.current) {
          const id = activeRef.current;
          setArchived((prev) => new Set(prev).add(id));
        } else if (error.status === 404 && team) void qc.invalidateQueries({ queryKey: keys.me });
        else if (error.status === 401) void qc.invalidateQueries({ queryKey: keys.me });
      }),
    [qc],
  );

  const selectTeam = useCallback(
    (teamId: string, why?: string) => {
      remember(me.id, teamId);
      setChosen(teamId);
      setNotice(why ?? null);
    },
    [me.id],
  );

  const value = useMemo<Workspace | null>(
    () =>
      active && role
        ? { me, teams, active, role, can: (c) => roleCan(role, c), selectTeam, notice, dismissNotice: () => setNotice(null), recheck }
        : null,
    [me, teams, active, role, selectTeam, notice, recheck],
  );

  if (admin && teamList.isPending) return <GateLoading />;
  if (teams.length === 0) return <>{settled ? admin ? <NoTeams me={me} /> : <AccessPending me={me} onCheck={recheck} /> : <GateLoading />}</>;
  if (!value) return settled ? <ChooseTeam me={me} teams={teams} onChoose={selectTeam} /> : <GateLoading />;
  if (!settled) return <GateLoading />;
  return <WorkspaceContext.Provider value={value}>{children}</WorkspaceContext.Provider>;
}

/** Remounts everything below when the user or team changes, so no screen keeps state that belonged to the old scope. */
export function ScopeBoundary({ children }: { children: ReactNode }) {
  return <Fragment key={scopeKey(useScope())}>{children}</Fragment>;
}
