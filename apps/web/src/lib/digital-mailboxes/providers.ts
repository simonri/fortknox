// Web stub (PLAN 4.10, RULINGS 1) of Accounted's src/lib/digital-mailboxes/providers.ts (channels, channels.api.06):
// the DigitalMailboxAvailability wire shape only, verbatim, for the Inkorg's mailbox row (documents.api.06). The
// owner's port replaces it.

export interface DigitalMailboxAvailability {
  receive: boolean;
  send: boolean;
}
