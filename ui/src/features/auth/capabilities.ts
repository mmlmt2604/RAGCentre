import type { TeamRole } from "../../api/types";

/** How a person acts in a team: a member's role there, or a platform administrator who holds none. */
export type Role = TeamRole | "platform_admin";

/**
 * What a role may do, as the server's role table has it. The server decides every request; the UI
 * asks this only to leave out the controls that would be refused.
 */
export type Capability =
  | "corpus:read"
  | "corpus:write" // corpora, documents, pipelines, runs, evaluation
  | "providers:manage" // the team's providers and their secrets
  | "members:manage"
  | "keys:own" // mint keys, and list and revoke one's own
  | "keys:manage" // list and revoke every key of the team
  | "audit:read" // the team's audit log
  | "system:admin"; // teams, users, shared providers, OCR services and garbage collection

const READ: Capability[] = ["corpus:read", "keys:own"];
const OWNER: Capability[] = [...READ, "corpus:write", "providers:manage", "members:manage", "keys:manage", "audit:read"];
const CAPABILITIES: Record<Role, readonly Capability[]> = {
  viewer: READ,
  editor: [...READ, "corpus:write"],
  owner: OWNER,
  platform_admin: [...OWNER, "system:admin"],
};

export const can = (role: Role | null, capability: Capability): boolean => role !== null && CAPABILITIES[role].includes(capability);

export const ROLE_LABEL: Record<Role, string> = { viewer: "Viewer", editor: "Editor", owner: "Owner", platform_admin: "Platform admin" };

/** The sentence a screen gives to someone who cannot do what the control would do. */
export function whoCan(capability: Capability): string {
  switch (capability) {
    case "corpus:write":
      return "Editors and owners";
    case "providers:manage":
    case "members:manage":
    case "keys:manage":
    case "audit:read":
      return "Owners";
    default:
      return "Platform administrators";
  }
}
