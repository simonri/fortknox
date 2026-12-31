// Web copy of Accounted's src/lib/digital-mailboxes/providers.ts (the server's port is
// api.notifications.digital_mailboxes.providers):
// the DigitalMailboxAvailability wire shape.

export interface DigitalMailboxAvailability {
  receive: boolean;
  send: boolean;
}
