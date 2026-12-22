// Fortknox: web copy of the send ways and parseSendWay of Accounted's src/lib/invoices/send-order.ts (invoicing.api.26), copied by parties.delta.01 for the customer and supplier pages.
/**
 * The ways an invoice can go out to a customer, in the recommended order.
 * A company may save its own order (company_settings.invoice_send_order):
 * the invoice editor then picks the first way in it that the invoice can
 * use. Each way is also the name of the editor channel it selects.
 */
export const SEND_ORDER_WAYS = ["peppol", "kivra", "billo", "email"] as const;

export type SendOrderWay = (typeof SEND_ORDER_WAYS)[number];

export function isSendOrderWay(value: unknown): value is SendOrderWay {
  return (
    typeof value === "string" &&
    (SEND_ORDER_WAYS as readonly string[]).includes(value)
  );
}

/** A customer's own way (customers.invoice_send_way) as the editor reads it: null when none is set or the stored value is not a way. */
export function parseSendWay(value: unknown): SendOrderWay | null {
  return isSendOrderWay(value) ? value : null;
}
