import { useEffect } from "react";
import { useWorkspace } from "./workspaceContext";

/**
 * A page for one thing, such as a corpus or a provider, belongs to the team that owns it. When the tab
 * acts in another team, this switches to the owner and says so, and returns false until the switch is
 * done, so the page never shows the thing with the other team's controls.
 */
export function useResourceTeam(teamId: string | null | undefined, what: string): boolean {
  const { active, teams, selectTeam } = useWorkspace();
  const owner = teamId && teamId !== active.id ? teams.find((t) => t.id === teamId) : undefined;
  useEffect(() => {
    if (owner) selectTeam(owner.id, `${what} belongs to ${owner.name}, so you are now working in ${owner.name}.`);
  }, [owner, what, selectTeam]);
  return !owner;
}
