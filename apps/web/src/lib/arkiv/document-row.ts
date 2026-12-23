// Types-only stub of ArkivDocumentRow from Accounted's src/app/api/arkiv/documents/route.ts (arkiv.api.01): the row
// GET /arkiv/documents lists, which the årsredovisning page's signed-copy picker reads (bookkeeping.delta.01). The
// route is the API's; arkiv brings the type with its port (the generated client, or this file). Row:
// docs/port/manifest/stubs/bookkeeping.csv.

export interface ArkivDocumentRow {
  document_id: string;
  created_at: string;
  file_name: string;
  /** The stored file's type and size: what a picker that sends the file on checks (accounted#42). */
  mime_type: string | null;
  file_size_bytes: number | null;
  /** What the document is called: read off its record, the file name when nothing was read. */
  title: string;
  /** The date the document carries; the upload date stands in when it has none. */
  document_date: string | null;
  doc_type: string | null;
  page_count: number | null;
  counterparty: string | null;
  amount: number | null;
  currency: string | null;
  /** An agreement's amount recurs: monthly, quarterly, yearly; null for a one-off or a non-agreement. */
  period: string | null;
  linked: {
    journal_entry_id: string | null;
    voucher: string | null;
    agreement_id: string | null;
    expected: number;
    held: boolean;
    unclassified: boolean;
    reading: boolean;
  };
  href: string;
}
