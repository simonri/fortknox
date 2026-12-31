// Web copy of Accounted's src/lib/digital-mailboxes/receive.ts (the server's port is
// api.notifications.digital_mailboxes.receive):
// the SyncResult answer of POST /digital-mailboxes/{provider}/sync.

export interface SyncResult {
  filed: number;
  already: number;
  noFile: number;
  failed: number;
  /** True when more documents wait than one run files. */
  more: boolean;
}
