/**
 * Stub of the RemovedInboxItem type of Accounted's src/lib/operations/inbox-restore.ts (agent.api.20): one item of
 * what GET /inkorg/items/removed answers as `data.removed_items`, as the Inkorg's Senast borttagna reads it
 * (removed-items-client and RemovedItems, documents.web.02). Type only, copied as the TS has it; the listing itself
 * is the API's. agent replaces this file when its web side needs more of the module. Row:
 * docs/port/manifest/stubs/documents.csv.
 */
export interface RemovedInboxItem {
  inbox_item_id: string;
  document_id: string;
  file_name: string | null;
  vendor_name: string | null;
  amount: number | null;
  currency: string | null;
  email_from: string | null;
  email_subject: string | null;
  removed_at: string;
  /** Who deleted it, as the decision row names them: the door and the person it acted for. */
  removed_by: { actor_type: string; user_id: string | null };
}
