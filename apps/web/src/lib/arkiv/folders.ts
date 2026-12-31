/** The part of Accounted's src/lib/arkiv/folders.ts the Dokument tree reads; the API sorts the types into folders (api.arkiv.folders). */
export type FolderKey =
  | "agreements"
  | "authority"
  | "corporate"
  | "receipts"
  | "supplier_invoices"
  | "customer_invoices"
  | "bank_statements"
  | "other"
  | "booked"
  | "untyped";

/** A folder with at most this many documents opens on arrival; a bigger one is a heading until clicked. */
export const OPEN_BY_DEFAULT_MAX = 12;

/** A folder's count and type mix over the whole archive (arkiv_document_type_counts), not over a loaded page. */
export interface FolderCount {
  key: FolderKey;
  count: number;
  types: Array<{ doc_type: string; count: number }>;
}

/** GET /arkiv/documents/folders. */
export interface ArkivFoldersResponse {
  total: number;
  folders: FolderCount[];
}

/** Open on arrival: the untyped folder always (it asks something), the others when they are small. */
export function openByDefault(_key: FolderKey, count: number): boolean {
  // Small folders open; a large untyped one is history still being read, not a pile to sort.
  return count <= OPEN_BY_DEFAULT_MAX;
}
