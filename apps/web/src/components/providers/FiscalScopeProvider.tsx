import type { ReactNode } from "react";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/providers/FiscalScopeProvider.tsx (import_export.web.06), mounted by every
 * dashboard shell (web_shell.delta.01): renders its children until the owner ports it.
 */
export function FiscalScopeProvider({ children }: { children: ReactNode }) {
  markPortStub(
    "src/components/providers/FiscalScopeProvider.tsx:FiscalScopeProvider",
  );
  return <>{children}</>;
}
