// Web stub (PLAN 4.10, RULINGS 1) of Accounted's src/lib/digital-mailboxes/types.ts (channels, channels.api.06): the
// provider ids only, verbatim, for the Inkorg's mailbox row (documents.api.06). The owner's port replaces it.

export const DIGITAL_MAILBOX_PROVIDERS = ["kivra", "billo"] as const;
export type DigitalMailboxProviderId =
  (typeof DIGITAL_MAILBOX_PROVIDERS)[number];
