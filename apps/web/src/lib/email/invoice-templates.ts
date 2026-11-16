// The two values of Accounted's src/lib/email/invoice-templates.ts (platform.api.03) the settings UI reads, copied for
// InvoiceEmailTextsSettings under EXECUTOR's web-copy rule (DECISIONS 2026-11-16 tenancy.web.03). The server side is
// services/api/src/api/mailer/invoice_templates.py; the body and signoff are LABELS' bodyInvoice and sincerely,
// spelled out because the templates stay on the server. services/api/src/api/tests/tenancy/
// test_invoice_email_web_copies.py reads this file and checks both values against the mailer's LABELS and
// INVOICE_EMAIL_PLACEHOLDER_KEYS; components/settings/connect-and-email-settings.test.ts pins the same literals here.

// Placeholder keys available in company-editable email texts
// (company_settings.invoice_email_texts). Rendered as a legend in the
// settings UI; kept here rather than in messages/*.json because ICU message
// syntax treats literal braces as interpolation.
export const INVOICE_EMAIL_PLACEHOLDER_KEYS = [
  "fakturanummer",
  "kundnamn",
  "förnamn",
  "företag",
  "förfallodatum",
  "belopp",
] as const;

// Display strings for the settings UI's input placeholder attributes.
// subject and greeting are functions in LABELS, so their pattern form is
// hand-written here.
export const INVOICE_EMAIL_DEFAULT_TEXTS = {
  sv: {
    subject: "Faktura {fakturanummer} från {företag}",
    greeting: "Hej {förnamn},",
    body: "Tack för ditt förtroende! Bifogat hittar du din faktura.",
    signoff: "Med vänliga hälsningar,",
  },
  en: {
    subject: "Invoice {fakturanummer} from {företag}",
    greeting: "Hi {förnamn},",
    body: "Thank you for your business. Attached you will find your invoice.",
    signoff: "Kind regards,",
  },
} as const;
