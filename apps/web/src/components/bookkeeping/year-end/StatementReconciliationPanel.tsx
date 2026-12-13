"use client";

// Stub of Accounted's src/components/bookkeeping/year-end/StatementReconciliationPanel.tsx (bookkeeping.web.11),
// brought in by bookkeeping.delta.08 for ResultStep, which mounts it after every year-end. It renders nothing instead
// of throwing, so the result of an executed bokslut stays readable: its /reports/statement-reconciliation route
// (reports.api.01) and src/lib/reports/statement-reconciliation.ts (reports.api.07) are not ported, and a fetch would
// answer every bokslut with a load error. Row: docs/port/manifest/stubs/bookkeeping.csv.

import { markPortStub } from "@/lib/port-stub";

/**
 * Årets resultat from the ledger, the declaration and the resultaträkning,
 * side by side, right after the bokslut is executed: the moment a mismatch
 * between the årsredovisning and INK2/NE can still be fixed before filing.
 */
export function StatementReconciliationPanel(_props: {
  periodId: string;
}): null {
  markPortStub(
    "src/components/bookkeeping/year-end/StatementReconciliationPanel.tsx:StatementReconciliationPanel",
  );
  return null;
}
