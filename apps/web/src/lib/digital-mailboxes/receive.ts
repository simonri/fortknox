// Web stub (PLAN 4.10, RULINGS 1) of Accounted's src/lib/digital-mailboxes/receive.ts (channels, channels.api.06):
// the SyncResult type only, verbatim, the answer of POST /digital-mailboxes/{provider}/sync as the Inkorg's
// Lägg till brevlåda reads it (documents.web.01). The owner's port replaces it.

export interface SyncResult {
  filed: number;
  already: number;
  noFile: number;
  failed: number;
  /** True when more documents wait than one run files. */
  more: boolean;
}
