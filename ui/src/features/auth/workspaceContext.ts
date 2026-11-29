import { createContext, useContext } from "react";
import type { Me } from "../../api/types";
import type { Capability, Role } from "./capabilities";

export interface TeamRef {
  id: string;
  slug: string;
  name: string;
  archived: boolean;
}

export interface Workspace {
  me: Me;
  /** Every team the person may act in. */
  teams: TeamRef[];
  /** The team this tab acts in. Chosen here, per tab; the server remembers nothing. */
  active: TeamRef;
  /** The person's role in the active team. */
  role: Role;
  can: (capability: Capability) => boolean;
  /** Act in another team. A notice says why when the app, not the person, chose. */
  selectTeam: (teamId: string, notice?: string) => void;
  notice: string | null;
  dismissNotice: () => void;
  /** Look at the team again: it may have been unarchived, or the person added or removed. */
  recheck: () => void;
}

export const WorkspaceContext = createContext<Workspace | null>(null);

export function useWorkspace(): Workspace {
  const workspace = useContext(WorkspaceContext);
  if (!workspace) throw new Error("useWorkspace must be used inside the signed-in app");
  return workspace;
}

/** Whether the person may do something in the team they act in. */
export function useCan(capability: Capability): boolean {
  return useWorkspace().can(capability);
}


/** Like `useCan`, for code that may run outside the signed-in app: without a workspace nothing is allowed. */
export function useMayDo(capability: Capability): boolean {
  return useContext(WorkspaceContext)?.can(capability) ?? false;
}
