/**
 * Accounted's src/lib/collections/overdue-banner.ts, in part: batchItemFor, which the invoice page calls
 * (invoicing.delta.01). The rest of the file is the banner's own and comes with OverdueCollectionBanner
 * (invoicing.web.08).
 */

/** The fields of a run's item (lib/collections/batch.ts BatchItem) the invoice page reads. */
export interface PageBatchItem {
  kind: "open" | "start" | "approve_step";
  invoice_id: string;
  start_step: "reminder" | "collection" | null;
}

/**
 * The invoice's item in the company's pending daily run, if the run proposes
 * to send it (a new handover or reminders on a delivered claim); a next step
 * to approve belongs to an open case, which shows its card instead.
 */
export function batchItemFor(
  items: readonly PageBatchItem[] | null | undefined,
  invoiceId: string,
): Pick<PageBatchItem, "kind" | "start_step"> | null {
  return (
    items?.find(
      (item) =>
        item.invoice_id === invoiceId &&
        (item.kind === "open" || item.kind === "start"),
    ) ?? null
  );
}
