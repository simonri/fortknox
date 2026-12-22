// Fortknox: web copy of the row predicates of Accounted's src/lib/invoices/overdue.ts (invoicing.api.25), copied by parties.delta.01 for the customer and supplier pages.

import { isCreditNoteDocument } from "@/lib/bookkeeping/credit-note-state";
import { isOwedInvoiceStatus } from "@/lib/bookkeeping/matchable-statuses";
import { daysBetweenIso, isPastDue, todayIsoStockholm } from "@/lib/dates/iso";
import type { InvoiceStatus } from "@/types";

/**
 * "Overdue" for a customer invoice is derived, never stored (crm#1084): a
 * real invoice the customer still owes money on whose due date has passed
 * (Europe/Stockholm calendar day). Nothing has to run for it to become true,
 * and extending the due date or registering the last payment ends it with
 * no status write, exactly like an expired quote (lib/invoices/quote-status).
 *
 * The stored status 'overdue' is legacy: the reminder run used to write it
 * after sending a reminder (gone since 2026-10-12), a payment storno past the
 * due date and the provider importers still do. It is read here as one more
 * owed status, never as the overdue fact itself, so a stored label can
 * neither keep an invoice "Förfallen" after its due date moved nor leave an
 * unreminded one looking on time.
 *
 * Partly paid invoices with an open remainder are overdue too: the
 * remainder is past due. Their status stays 'partially_paid' everywhere (it
 * decides what may be done with them), and the overdue fact is shown next
 * to it by the views that list overdue invoices.
 *
 * A status, never a booking: nothing here touches the ledger, so
 * kontantmetoden and faktureringsmetoden read it the same way.
 */

export interface OverdueInvoiceInput {
  status: string;
  /** YYYY-MM-DD. */
  due_date?: string | null;
  /** The customer's open share; a missing value counts as still owed. */
  remaining_amount?: number | null;
  /** Older rows can lack it; a missing value is 'invoice'. */
  document_type?: string | null;
  /** A credit note (kreditfaktura) is never a receivable: a link, or a total below zero. */
  credited_invoice_id?: string | null;
  total?: number | string | null;
}

/**
 * The customer still owes on this invoice, whatever the due date: the row
 * predicate of the server's filterOwedInvoices. The list's Obetalda view and its
 * count, the status sections and the overdue rule all ask it, so a partly
 * paid invoice with money left is owed on every one of them.
 */
export function isInvoiceOwed(invoice: OverdueInvoiceInput): boolean {
  if (!isOwedInvoiceStatus(invoice.status)) return false;
  // Proformas, delivery notes and quotes carry a date but no receivable.
  if ((invoice.document_type || "invoice") !== "invoice") return false;
  if (isCreditNoteDocument(invoice)) return false;
  return !(
    typeof invoice.remaining_amount === "number" &&
    invoice.remaining_amount <= 0
  );
}

/** The invoice has an unpaid remainder past its due date. */
export function isInvoiceOverdue(
  invoice: OverdueInvoiceInput,
  today: string = todayIsoStockholm(),
): boolean {
  return (
    isInvoiceOwed(invoice) &&
    !!invoice.due_date &&
    isPastDue(invoice.due_date, today)
  );
}

/** Whole days past the due date, at least 1 (the day after the due date is day 1). */
export function invoiceDaysOverdue(
  dueDate: string,
  today: string = todayIsoStockholm(),
): number {
  return Math.max(1, daysBetweenIso(dueDate, today));
}

/**
 * The status every surface reports (lists, API, MCP): 'sent' and the
 * legacy stored 'overdue' follow the due date, every other status is the
 * stored one. Every action that accepts one of the pair accepts the other,
 * so reporting either never promises an action the invoice refuses.
 */
export function effectiveInvoiceStatus(
  invoice: OverdueInvoiceInput & { status: InvoiceStatus | string },
  today: string = todayIsoStockholm(),
): string {
  if (invoice.status !== "sent" && invoice.status !== "overdue")
    return invoice.status;
  return isInvoiceOverdue(invoice, today) ? "overdue" : "sent";
}
