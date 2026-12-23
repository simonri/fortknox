import { markPortStub } from "@/lib/port-stub";
import type { SkattekontoLedgerAccount } from "@/lib/skatteverket/skattekonto-account";
import type {
  SkattekontoBatchRowResult,
  SkattekontoTransactionWithSuggestion,
} from "@/types/skatteverket";

/**
 * Stub of Accounted's src/components/skattekonto/SkattekontoBookDialog.tsx (tax.web.01), the "Bokför" dialog of a
 * skattekonto row. The reconciliation flow (AccountOverview, reconciliation.web.01) keeps it mounted for the
 * skattekonto account, so it must not throw: it renders nothing until the owner ports it, which leaves the row's
 * Bokför button inert. Row: docs/port/manifest/stubs/reconciliation.csv.
 */
export default function SkattekontoBookDialog(_props: {
  row: SkattekontoTransactionWithSuggestion | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onBooked: (rowId: string, result: SkattekontoBatchRowResult) => void;
  onMatch?: () => void;
  /** Opens the manual match view for a row a summarised verifikat covers. */
  onLinkCovered?: () => void;
  onLinked?: () => void;
  /** The company's skattekonto account (1630, or 2012). */
  skattekontoAccount?: SkattekontoLedgerAccount;
}) {
  markPortStub("src/components/skattekonto/SkattekontoBookDialog.tsx:default");
  return null;
}
