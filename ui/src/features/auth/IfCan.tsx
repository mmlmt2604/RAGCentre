import type { ReactNode } from "react";
import type { Capability } from "./capabilities";
import { useCan } from "./workspaceContext";

/** Shows its children only to a role that may do what they do. The server still decides every request. */
export function IfCan({ capability, children }: { capability: Capability; children: ReactNode }) {
  return useCan(capability) ? <>{children}</> : null;
}
