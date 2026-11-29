/**
 * Web copy, in part, of Accounted's src/lib/invoices/recurring-placeholders.ts (invoicing; the API's port is
 * services/api/src/api/invoices/recurring_placeholders.py), copied verbatim by invoicing.web.05 for
 * NewRecurringScheduleDialog: the placeholder keys and the period-placeholder check. The substitution itself runs on
 * the API when an invoice is spawned.
 */

/**
 * Placeholders a recurring schedule may use in its notes and line
 * descriptions. Substituted when the invoice is spawned (cron or "Skapa
 * faktura nu"), never when the schedule is saved, so "Fakturan avser
 * {månad} {år}" reads differently on every generated faktura.
 *
 * Same {key} syntax and matcher as the invoice email texts
 * (lib/email/user-text.ts applyPlaceholders): case-insensitive, whitespace
 * inside the braces ignored, unknown keys left intact. Swedish keys on
 * purpose: the invoice editor and the email texts already speak Swedish to
 * the user, and the customer never sees the key, only the value.
 */
export const RECURRING_PLACEHOLDER_KEYS = [
  "månad",
  "nästa månad",
  "föregående månad",
  "år",
  "periodstart",
  "periodslut",
  "nästa periodstart",
] as const;

/** The keys that only resolve when the schedule has a period_start. */
export const RECURRING_PERIOD_PLACEHOLDER_KEYS = [
  "periodstart",
  "periodslut",
  "nästa periodstart",
] as const;

const PERIOD_TOKEN_RE = new RegExp(
  `\\{\\s*(${RECURRING_PERIOD_PLACEHOLDER_KEYS.map((k) => k.replace(/\s+/g, "\\s+")).join("|")})\\s*\\}`,
  "i",
);

/** True when any of the texts uses a period placeholder. */
export function mentionsPeriodPlaceholder(
  texts: ReadonlyArray<string | null | undefined>,
): boolean {
  return texts.some((t) => typeof t === "string" && PERIOD_TOKEN_RE.test(t));
}
