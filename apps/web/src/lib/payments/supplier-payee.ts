// Web copy of giroMessage from Accounted's src/lib/payments/supplier-payee.ts (server port: services/api/src/api/transactions/payments/supplier_payee.py), for the bank payment components (banking.web.09).

/**
 * The receiver-side giro message field is 25 positions. The payment file cuts
 * its unstructured remittance (Ustrd) to it, and Open Payments' swedish-giro
 * product takes a message (invoiceRef) of 1 to 25 characters and refuses a
 * longer one before the bank sees it (REFERENCE_INVALID, crm#1875).
 */
export const GIRO_MESSAGE_MAX = 25;

/**
 * A free-text payment message as a giro takes it: composed (NFC, so an "ö"
 * written as "o" plus a mark counts as one character and is never split),
 * trimmed, then the first GIRO_MESSAGE_MAX characters (code points, the unit
 * the provider counts), without a trailing space left by the cut. Empty when
 * nothing is left. Every payee gets the same cut, as the payment file always
 * gave its Ustrd.
 */
export function giroMessage(value: string): string {
  return [...value.normalize("NFC").trim()]
    .slice(0, GIRO_MESSAGE_MAX)
    .join("")
    .trimEnd();
}
