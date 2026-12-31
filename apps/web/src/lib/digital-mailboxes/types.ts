// Web copy of Accounted's src/lib/digital-mailboxes/types.ts (the server's port is
// api.notifications.digital_mailboxes.types): the provider ids and their guard.

export const DIGITAL_MAILBOX_PROVIDERS = ["kivra", "billo"] as const;
export type DigitalMailboxProviderId =
  (typeof DIGITAL_MAILBOX_PROVIDERS)[number];

export function isDigitalMailboxProvider(
  value: unknown,
): value is DigitalMailboxProviderId {
  return (
    typeof value === "string" &&
    (DIGITAL_MAILBOX_PROVIDERS as readonly string[]).includes(value)
  );
}
