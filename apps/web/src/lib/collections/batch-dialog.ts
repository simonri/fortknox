// BATCH_REVIEW_QUERY, BATCH_REVIEW_HREF, batchItemStep and batchRowKey of Accounted's src/lib/collections/batch-dialog.ts
// (invoicing.api.16), copied ahead for the Att göra row (reports.web.01). Invoicing takes the file over.
import type { BatchItem } from "./batch";

/** The /pending deep link the Att göra row opens: the page opens the pending batch's review dialog. */
export const BATCH_REVIEW_QUERY = "review";
export const BATCH_REVIEW_HREF = `/pending?${BATCH_REVIEW_QUERY}=collections_daily_batch`;

/**
 * The step an item proposes: a new handover or a reminder start names its
 * first step; a next step to approve is the reminder or the inkassokrav the
 * provider waits to send.
 */
export function batchItemStep(
  item: Pick<BatchItem, "kind" | "start_step" | "decision_kind">,
): "reminder" | "collection" {
  if (item.kind === "approve_step")
    return item.decision_kind === "approve_reminder"
      ? "reminder"
      : "collection";
  return item.start_step === "collection" ? "collection" : "reminder";
}

/**
 * The run's row in owner words ("3 förfallna fakturor föreslås för
 * påminnelse"): the step every remaining item proposes, or "inkasso" when
 * they differ. The i18n key (collections namespace) takes `count`.
 */
export function batchRowKey(
  items: ReadonlyArray<
    Pick<BatchItem, "kind" | "start_step" | "decision_kind">
  >,
): "batch_row_reminder" | "batch_row_collection" | "batch_row_mixed" {
  const steps = new Set(items.map(batchItemStep));
  if (steps.size === 1)
    return steps.has("reminder")
      ? "batch_row_reminder"
      : "batch_row_collection";
  return items.length === 0 ? "batch_row_reminder" : "batch_row_mixed";
}
