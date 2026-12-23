/**
 * Web copy of Accounted's src/lib/invoices/reminders-enabled.ts (invoicing.api.11, the API port is
 * api.invoices.reminders_enabled): the product-wide reminder switch InvoiceSettingsForm reads (off in Accounted) and
 * remindersActiveFor, verbatim. Pinned by apps/web/src/lib/settings/owner-value-stubs.test.ts.
 */
export const REMINDERS_SENDING_ENABLED = false as boolean;

/**
 * Whether automatic reminders actually go out for a company: the product-wide
 * switch above AND the company's own "Skicka automatiska påminnelser" toggle.
 *
 * Only an explicit true turns a company on: a missing value counts as off,
 * mirroring the opt-in default (migration 20261025084600).
 *
 * Every surface that tells a user "reminders are sent after N days" must read
 * this, never the company setting alone: the setting can be on while nothing
 * sends, so read by itself it promises a schedule nothing runs (crm#95). The
 * settings page keeps reading REMINDERS_SENDING_ENABLED directly because its
 * notice is about the product-wide state, whatever the toggle says.
 *
 * `sendingEnabled` is a parameter only so tests can pin the truth table for
 * both switch states; callers never pass it.
 */
export function remindersActiveFor(
  companySetting: boolean | null | undefined,
  sendingEnabled: boolean = REMINDERS_SENDING_ENABLED,
): boolean {
  return sendingEnabled && companySetting === true;
}
