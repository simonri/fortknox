/**
 * Web copy of Accounted's src/lib/invoices/credit-note-send-mode.ts (invoicing.api.04; the server port is
 * services/api/src/api/invoices/seller_vat_number.py get_credit_note_send_mode), copied verbatim by invoicing.web.01.
 */
export function getCreditNoteSendMode(input: {
  customerHasEmail: boolean;
  isSandbox: boolean;
  canEmail: boolean;
}): "email" | "manual" {
  return input.customerHasEmail && !input.isSandbox && input.canEmail
    ? "email"
    : "manual";
}
