/**
 * Web copy of Accounted's src/lib/invoices/reminders-enabled.ts (the API port is api.invoices.reminders_enabled): the
 * product-wide switch for automatic invoice reminders and remindersActiveFor.
 *
 * On only for exactly "true" in FORTKNOX_REMINDERS_SENDING_ENABLED (Accounted's NEXT_PUBLIC_REMINDERS_SENDING_ENABLED),
 * an operator's decision, read at build time: set it as the API's variable of the same name, then redeploy. Unset,
 * everything stays dark: no batch is gathered, nothing sends, and no turn-on offer shows. Each company still turns
 * reminders on itself, and its batches wait for approval.
 */
export const REMINDERS_SENDING_ENABLED: boolean =
  import.meta.env.FORTKNOX_REMINDERS_SENDING_ENABLED === "true";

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
 * settings page keeps reading REMINDERS_SENDING_ENABLED directly because
 * whether the schedule shows at all is about the product-wide state, whatever
 * the toggle says.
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
