import type { InvoiceCollectionAvailability } from "@/components/collections/case-client";
import type { EntryCase, EntryInvoice } from "@/lib/collections/invoice-entry";
import type { PageBatchItem } from "@/lib/collections/overdue-banner";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/collections/OverdueCollectionBanner.tsx (invoicing.web.08): the overdue banner with its one send button. It renders nothing until the owner ports it.
 */
interface OverdueCollectionBannerProps {
  invoiceId: string;
  invoice: EntryInvoice & { total?: number | null; currency?: string | null };
  availability: InvoiceCollectionAvailability;
  openCase: EntryCase | null;
  canWrite: boolean;
  canManage: boolean;
  today: string;
  refreshKey?: number;
  batchItem?: Pick<PageBatchItem, "kind" | "start_step"> | null;
  onSend: () => void;
}

export function OverdueCollectionBanner(_props: OverdueCollectionBannerProps) {
  markPortStub(
    "src/components/collections/OverdueCollectionBanner.tsx:OverdueCollectionBanner",
  );
  return null;
}
