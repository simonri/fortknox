import type { CustomerLossView } from "@/components/customer-loss/use-customer-loss";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/customer-loss/CustomerLossNote.tsx (invoicing.web.09): the page's kundförlust line. It renders nothing until the owner ports it.
 */
interface CustomerLossNoteProps {
  view: CustomerLossView | null;
}

export function CustomerLossNote(_props: CustomerLossNoteProps) {
  markPortStub(
    "src/components/customer-loss/CustomerLossNote.tsx:CustomerLossNote",
  );
  return null;
}
