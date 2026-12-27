import { TO_BOOK_RETURN_PARAM } from "@/lib/bookkeeping/to-book";
import { INKORG_FOCUS_QUERY, INKORG_HREF } from "@/lib/inkorg/flag";
import type { IntakeSourceId } from "@/lib/intake/sources";
import { markPortStub } from "@/lib/port-stub";
import type { ListTabInvoice } from "@/lib/supplier-invoices/list-tabs";

/**
 * Part of Accounted's src/components/dashboard/StepItems.tsx (reports.web.06): its types and inboxFocusHref with their
 * TS bodies (Att bokföra's document rows, Att göra's rows), and StepItems as a stub that renders nothing, since it
 * reads some fifteen tables of other modules. The owner's port of the Hem steps replaces this file.
 */

export type StepItemsKind =
  | "attest"
  | "to_pay"
  | "overdue"
  | "missing_underlag"
  | "inbox"
  | "bank_rows"
  | "to_book"
  | "matches"
  | "skattekonto"
  | "settlements"
  | "collected_payments"
  | "collection_decision"
  | "collection_attention"
  | "held_documents"
  | "unclassified"
  | "field_review"
  | "peppol_failed"
  | "deadlines"
  | "agreement_missed"
  | "given";

export interface StepItem {
  id: string;
  name: string;
  date: string | null;
  amount: number | null;
  currency: string | null;
  href: string;
  /** An inbox document: the door it came through. */
  door?: IntakeSourceId;
}

/** What a step's table tells the step's fields: the earliest date, and the sum when every item is listed. */
export interface StepItemsSummary {
  earliest: string | null;
  sum: { value: number; currency: string | null } | null;
}

export type SupplierInvoiceRow = ListTabInvoice & {
  id: string;
  supplier?: { name?: string | null } | null;
  supplier_invoice_number?: string | null;
  arrival_number?: number | null;
  total?: number | null;
  currency?: string | null;
};

/**
 * The Inkommande address that opens one document in its focus view
 * (InkorgPage reads `fokus`), with the list to return to when it was opened
 * from Att bokföra (`tillbaka`, InkorgPage reads it through toBookReturnPath).
 */
export function inboxFocusHref(
  href: string,
  id: string,
  back?: string | null,
): string {
  if (href !== INKORG_HREF) return href;
  const params = new URLSearchParams({ [INKORG_FOCUS_QUERY]: id });
  if (back) params.set(TO_BOOK_RETURN_PARAM, back);
  return `${INKORG_HREF}?${params}`;
}

/** What stands behind a count row, inside its Börja step. Stub: the step keeps its heading and its way to the page. */
export function StepItems(_props: {
  kind: StepItemsKind;
  total: number;
  href: string;
  /** kind="given": the rows, already read by the page. */
  items?: StepItem[];
}) {
  markPortStub("src/components/dashboard/StepItems.tsx:StepItems");
  return null;
}
