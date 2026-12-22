// Web stub (PLAN 4.10, RULINGS 1) of Accounted's src/lib/digital-mailboxes/sending-status.ts (channels,
// channels.api.06): DigitalMailboxSendingState and sendingStateOf, verbatim, for the Inkorg's mailbox row
// (documents.api.06), pinned by sending-status.test.ts. The owner's port replaces it.

/**
 * Where the company's sending through a provider stands: active; pending,
 * while the provider has not yet accepted Accounted's access request (the
 * company already sends through it via another service); rejected, when the
 * provider declined that request; off otherwise (never switched on, or
 * switched off). The Inkorg row shows it, and a send refused while it is not
 * active names it (lib/digital-mailboxes/sending-not-active.ts).
 */
export type DigitalMailboxSendingState =
  | "off"
  | "pending"
  | "rejected"
  | "active";

/** See DigitalMailboxSendingState: from the connection's send_state and its access request (ConnectionSummary). */
export function sendingStateOf(
  connection: {
    send_state?: string | null;
    send_request?: "pending" | "rejected" | null;
  } | null,
): DigitalMailboxSendingState {
  if (connection?.send_state === "active") return "active";
  return connection?.send_request ?? "off";
}

/** The providers' own names: brand names, the same in every locale. Copied early by parties.delta.01. */
export const DIGITAL_MAILBOX_PROVIDER_NAMES: Record<"kivra" | "billo", string> =
  {
    kivra: "Kivra",
    billo: "Billo",
  };
