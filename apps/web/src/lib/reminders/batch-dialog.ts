// REMINDER_BATCH_REVIEW_HREF of Accounted's src/lib/reminders/batch-dialog.ts (invoicing.api.27), copied ahead for the
// Att göra row (reports.web.01) with the operation type of lib/reminders/batch.ts. Invoicing takes the file over.
import { BATCH_REVIEW_QUERY } from "@/lib/collections/batch-dialog";

const REMINDER_BATCH_TYPE = "reminder_daily_batch";

/** The /pending deep link the Att göra row opens: the page opens the pending reminder batch's dialog. */
export const REMINDER_BATCH_REVIEW_HREF = `/pending?${BATCH_REVIEW_QUERY}=${REMINDER_BATCH_TYPE}`;
