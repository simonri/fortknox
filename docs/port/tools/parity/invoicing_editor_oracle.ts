/**
 * Oracle for invoicing.api.05's lib/invoices/editor/payment-summary.ts: buildEditorPaymentSummary with the line
 * describeEditorPaymentSummary makes of it, paymentReason under every {lang, showOcr} and paymentTermsTexts. The
 * summary is projected to plain data (a QR's optional fields as null, a payment row's emphasis as null when absent),
 * which the Python side projects the same way. voucher-preview.ts' two exports are recorded directly. Recorded by
 * docs/port/tools/parity/record_invoicing_editor.py.
 */
import {
  buildEditorPaymentSummary,
  describeEditorPaymentSummary,
  type EditorPaymentSummaryInput,
  paymentReason,
  paymentTermsTexts,
} from "@/lib/invoices/editor/payment-summary";

const CONTEXTS = [
  { lang: "sv", showOcr: true },
  { lang: "sv", showOcr: false },
  { lang: "en", showOcr: true },
  { lang: "en", showOcr: false },
] as const;

export function paymentSummary(input: EditorPaymentSummaryInput): unknown {
  const summary = buildEditorPaymentSummary(input);
  const qr = summary.qr as Record<string, unknown>;
  return {
    summary: {
      bankName: summary.bankName,
      methods: summary.methods.map((row) => ({
        key: row.key,
        label: row.label,
        value: row.value,
        emphasis: (row as { emphasis?: boolean }).emphasis ?? null,
      })),
      reference: summary.reference,
      paymentLink: summary.paymentLink,
      qr: {
        kind: qr.kind ?? null,
        mode: qr.mode ?? null,
        caption: qr.caption ?? null,
        payload: qr.payload ?? null,
        amount: qr.amount ?? null,
        reason: qr.reason ?? null,
      },
      payeeMissing: summary.payeeMissing,
      storedAccountUsable: summary.storedAccountUsable,
    },
    parts: describeEditorPaymentSummary(summary),
    reasons: CONTEXTS.map((ctx) => paymentReason(summary, ctx)),
    terms: (["sv", "en"] as const).flatMap((lang) =>
      [false, true].map((lateInterestInvoice) =>
        paymentTermsTexts(input.settings, lang, { lateInterestInvoice }),
      ),
    ),
  };
}
