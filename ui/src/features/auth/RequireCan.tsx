import { Lock } from "lucide-react";
import type { ReactNode } from "react";
import { EmptyState } from "../../components/States";
import { ROLE_LABEL, whoCan, type Capability } from "./capabilities";
import { useWorkspace } from "./workspaceContext";

/** A page only some roles may use. Others get the reason and who to ask, never a form the server would refuse. */
export function RequireCan({ capability, what, children }: { capability: Capability; what: string; children: ReactNode }) {
  const { can, role, active } = useWorkspace();
  if (can(capability)) return <>{children}</>;
  return (
    <div className="page-pad narrow-page">
      <EmptyState icon={Lock} title="You do not have access to this page">
        <p>
          {whoCan(capability)} can {what}. You are {ROLE_LABEL[role] === "Owner" ? "an" : "a"} {ROLE_LABEL[role].toLowerCase()} in {active.name}.
        </p>
        <p>Ask an owner of {active.name} if you need it.</p>
      </EmptyState>
    </div>
  );
}
