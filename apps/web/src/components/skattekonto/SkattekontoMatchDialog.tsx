import { markPortStub } from "@/lib/port-stub";
import type { SkattekontoLedgerAccount } from "@/lib/skatteverket/skattekonto-account";
import type { StoredSkattekontoTransaction } from "@/types/skatteverket";

/**
 * Stub of Accounted's src/components/skattekonto/SkattekontoMatchDialog.tsx (tax.web.01), the "Matcha mot verifikat"
 * dialog the book dialog hands a row with a ledger twin to. The reconciliation flow (AccountOverview,
 * reconciliation.web.01) keeps it mounted for the skattekonto account, so it must not throw: it renders nothing until
 * the owner ports it. Row: docs/port/manifest/stubs/reconciliation.csv.
 */
export function SkattekontoMatchDialog(_props: {
  row: StoredSkattekontoTransaction | null;
  /** Several rows ticked together on the Skattekonto page, matched to one verifikat. */
  rows?: StoredSkattekontoTransaction[] | null;
  open: boolean;
  onClose: () => void;
  onMatched: () => void;
  /** The company's skattekonto account (1630, or 2012). */
  skattekontoAccount?: SkattekontoLedgerAccount;
}) {
  markPortStub(
    "src/components/skattekonto/SkattekontoMatchDialog.tsx:SkattekontoMatchDialog",
  );
  return null;
}
