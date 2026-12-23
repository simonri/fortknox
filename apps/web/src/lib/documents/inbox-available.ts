// Types-only stub of AvailableInboxDoc from Accounted's src/lib/documents/inbox-available.ts (documents.api.04): the
// row GET /documents/inbox-available answers, which InboxDocumentPicker lists. documents replaces this file with the
// port. Row: docs/port/manifest/stubs/bookkeeping.csv.
export interface AvailableInboxDoc {
  inbox_item_id: string;
  document_id: string;
  file_name: string;
  mime_type: string | null;
  file_size_bytes: number;
  source: string | null;
  created_at: string;
  supplier_name: string | null;
  amount: number | null;
  currency: string | null;
  invoice_date: string | null;
}
