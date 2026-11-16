// The values of Accounted's src/lib/email/reminder-templates.ts (platform.api.03) the settings UI reads, copied for
// ReminderEmailTextsSettings under EXECUTOR's web-copy rule (DECISIONS 2026-11-16 tenancy.web.05). The server side is
// services/api/src/api/mailer/reminder_templates.py, which renders the stock mail from the same patterns.
// services/api/src/api/tests/tenancy/test_reminder_email_web_copies.py reads this file and checks both values
// against the mailer's REMINDER_EMAIL_DEFAULT_TEXTS and REMINDER_EMAIL_PLACEHOLDER_KEYS.

export type ReminderLevelKey = "level_1" | "level_2" | "level_3";

// Placeholder keys available in company-editable reminder texts
// (company_settings.reminder_text_overrides). Rendered as a legend in the
// settings UI; kept here rather than in messages/*.json because ICU message
// syntax treats literal braces as interpolation.
export const REMINDER_EMAIL_PLACEHOLDER_KEYS = [
  "fakturanummer",
  "kundnamn",
  "förnamn",
  "företag",
  "fakturadatum",
  "förfallodatum",
  "belopp",
  "dagar",
] as const;

/**
 * Default subject/body per reminder level, in placeholder-pattern form.
 * Single source of truth: the stock mail renders these same patterns through
 * the same substitution pipeline as company overrides, so the settings-UI
 * prefill is exactly what goes out and cannot drift from the send path.
 *
 * Level 3 is deliberately an inkassovarning (final notice before collection),
 * as Swedish practice expects: it names the 8-day window and that the claim
 * is handed to inkasso with added statutory costs (lag 1981:739). TEXT only:
 * fee and interest math live in the reminder processor and are unaffected by
 * anything here or in company overrides.
 *
 * The stock subject additionally gets ' (inkl. dröjsmålsränta)' appended when
 * surcharges apply (see generateReminderEmailSubject); an override replaces
 * the whole line and gets no automatic suffix.
 */
export const REMINDER_EMAIL_DEFAULT_TEXTS: Record<
  ReminderLevelKey,
  { subject: string; body: string }
> = {
  level_1: {
    subject: "Vänlig påminnelse: Faktura {fakturanummer} - {belopp}",
    body:
      "Vi vill påminna dig om att faktura {fakturanummer} förföll till betalning den {förfallodatum}. " +
      "Om du redan har betalat kan du bortse från denna påminnelse.",
  },
  level_2: {
    subject: "Andra påminnelsen: Faktura {fakturanummer} - {belopp}",
    body:
      "Trots vår tidigare påminnelse har vi ännu inte mottagit betalning för faktura {fakturanummer} " +
      "som förföll den {förfallodatum}.\n\n" +
      "Vi ber dig vänligen att omgående reglera detta belopp för att undvika ytterligare åtgärder.",
  },
  level_3: {
    subject: "Slutlig påminnelse: Faktura {fakturanummer} - {belopp}",
    body:
      "Detta är en slutlig påminnelse och inkassovarning gällande faktura {fakturanummer}.\n\n" +
      "Fakturan förföll till betalning den {förfallodatum} och vi har trots tidigare påminnelser " +
      "ännu inte mottagit din betalning.\n\n" +
      "Om full betalning inte har kommit oss tillhanda inom 8 dagar från detta meddelande " +
      "överlämnas fordran till inkasso, vilket medför ytterligare kostnader för dig enligt " +
      "lag (1981:739) om ersättning för inkassokostnader m.m.",
  },
};
