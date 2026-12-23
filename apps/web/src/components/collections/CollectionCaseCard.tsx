import type {
  CollectionCaseView,
  InvoiceCollectionAvailability,
} from "@/components/collections/case-client";
import type { WithdrawFeeInfo } from "@/lib/collections/stages";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/collections/CollectionCaseCard.tsx (invoicing.web.08): the invoice's collection case. It renders nothing until the owner ports it.
 */
interface CollectionCaseCardProps {
  invoiceId: string;
  view: CollectionCaseView;
  availability: InvoiceCollectionAvailability;
  withdrawFee: WithdrawFeeInfo | null;
  invoiceStatus: string;
  canWrite: boolean;
  onChanged: (next: CollectionCaseView) => void;
  onRefresh: () => Promise<void> | void;
  onOpenHandover: () => void;
  placement?: "top" | "history";
}

export function CollectionCaseCard(_props: CollectionCaseCardProps) {
  markPortStub(
    "src/components/collections/CollectionCaseCard.tsx:CollectionCaseCard",
  );
  return null;
}
