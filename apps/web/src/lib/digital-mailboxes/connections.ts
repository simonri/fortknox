// Web copy of Accounted's src/lib/digital-mailboxes/connections.ts (the server's port is
// api.notifications.digital_mailboxes.connections):
// the ConnectionSummary wire shape GET /digital-mailboxes answers.
import type { DigitalMailboxProviderId } from "./types";

export type ReceiveState = "off" | "pending" | "active" | "ended";
export type SendState = "off" | "active" | "ended";

export interface SenderRequest {
  ref: string;
  status: "pending" | "rejected";
  requested_at: string;
  requested_by: string | null;
}

export interface ConnectionSummary {
  provider: DigitalMailboxProviderId;
  receive_state: ReceiveState;
  receive_connected_at: string | null;
  last_synced_at: string | null;
  send_state: SendState;
  send_activated_at: string | null;
  /** The company is a sender through another service: Accounted's access request waits for the provider, or was rejected. */
  send_request: SenderRequest["status"] | null;
  last_error: string | null;
  last_error_at: string | null;
  /** Billo: the postal address that scans to the mailbox, when Billo gave one. */
  postal_address: unknown;
}
