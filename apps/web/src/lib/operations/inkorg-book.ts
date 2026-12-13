/**
 * Stub of the InkorgBooked type of Accounted's src/lib/operations/inkorg-book.ts (agent.api.21): what POST
 * /inkorg/items/{id}/book answers as `data`, as the Inkorg page reads it (InkorgPage, documents.web.02). Type only,
 * copied as the TS has it; the booking itself is the API's. agent replaces this file when its web side needs more of
 * the module. Row: docs/port/manifest/stubs/documents.csv.
 */
import type { OneClickForm } from "./inkorg-one-click";

export interface InkorgBooked {
  form: OneClickForm;
  /** The verifikat that books the purchase: the one verifikat, else the registration (under kontantmetoden the payment). */
  journal_entry_id: string | null;
  /** Its voucher label (A71). */
  voucher: string | null;
  supplier_id: string | null;
  /** A supplier card was created for it. */
  supplier_created: boolean;
  supplier_invoice_id: string | null;
  transaction_id: string | null;
  /** register_and_settle: whether the payment was booked too (false: registered, not settled). */
  settled: boolean | null;
  settlement_error: {
    code: string;
    message: string;
    message_en?: string;
  } | null;
}
