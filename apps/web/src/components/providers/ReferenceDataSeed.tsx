import type { ReactNode } from "react";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/providers/ReferenceDataSeed.tsx (import_export.web.05), mounted by the shell (web_shell.web.01): renders its
 * children until the owner ports it. The real one seeds the reference-data cache with the layout's lists.
 */
export function ReferenceDataSeed({
  children,
}: {
  children: ReactNode;
  companyId: string;
  fiscalPeriods?: unknown[];
  cashAccounts?: unknown[];
  settings?: unknown;
}) {
  markPortStub(
    "src/components/providers/ReferenceDataSeed.tsx:ReferenceDataSeed",
  );
  return <>{children}</>;
}
