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
  | "system:admin"; // OCR services and garbage collection

const READ: Capability[] = ["corpus:read"];
const CAPABILITIES: Record<Role, readonly Capability[]> = {
  viewer: READ,
  editor: [...READ, "corpus:write"],
  owner: [...READ, "corpus:write", "providers:manage", "members:manage"],
  platform_admin: [...READ, "corpus:write", "providers:manage", "members:manage", "system:admin"],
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
      return "Owners";
    default:
      return "Platform administrators";
  }
}
