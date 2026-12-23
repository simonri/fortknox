// The shapes of Accounted's src/lib/reports/statement-reconciliation.ts the browser reads (owner-value copy, RULINGS
// 1, brought in by bookkeeping.web.11 for StatementReconciliationPanel); reports (reports.api.07) owns the file.

export type ReconciliationFamily = "ledger" | "statutory" | "operational";

export interface ReconciliationFigure {
  /** Swedish surface name, as the user sees it in the app. */
  surface: string;
  family: ReconciliationFamily;
  /** Whole kronor, or null when the surface cannot produce a figure. */
  aretsResultat: number | null;
  /** Why the figure is null, or why it legitimately differs. */
  note?: string;
}

export interface StatementReconciliation {
  fiscalYear: {
    id: string;
    name: string;
    start: string;
    end: string;
    isClosed: boolean;
  };
  figures: ReconciliationFigure[];
  /** Human-readable mismatches that need attention. Empty means reconciled. */
  disagreements: string[];
  isReconciled: boolean;
}
