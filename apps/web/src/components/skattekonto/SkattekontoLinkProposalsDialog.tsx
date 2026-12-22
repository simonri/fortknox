import { markPortStub } from "@/lib/port-stub";
import type { SkattekontoLedgerAccount } from "@/lib/skatteverket/skattekonto-account";

/**
 * Stub of Accounted's src/components/skattekonto/SkattekontoLinkProposalsDialog.tsx (tax.web.03): every skattekonto
 * proposal linked in one previewed action (PH 171). AccountOverview (reconciliation.delta.01) opens it from "Koppla N
 * föreslagna" on the skattekonto, so it must not throw: it renders nothing until the owner ports it.
 * Row: docs/port/manifest/stubs/reconciliation.csv.
 */
export function SkattekontoLinkProposalsDialog(_props: {
  open: boolean;
  /** The company's skattekonto account (1630, or 2012), as the server reported it. */
  skattekontoAccount: SkattekontoLedgerAccount;
  onOpenChange: (open: boolean) => void;
  /** Called after links were made or undone, so the caller reloads its rows. */
  onLinked?: () => void;
  /** The row the person came from: said so when no proposal holds it. */
  focusRowId?: string | null;
  /** Opens the manual match view; omitted, the dialog navigates there. */
  onManual?: () => void;
}) {
  markPortStub(
    "src/components/skattekonto/SkattekontoLinkProposalsDialog.tsx:SkattekontoLinkProposalsDialog",
  );
  return null;
}
