/**
 * What GET /invoices/{id}/customer-loss answers: the types of Accounted's
 * src/lib/customer-loss/view.ts (with VatShare of amounts.ts and
 * CustomerLossErrorCode of errors.ts). The view itself is built on the API
 * (api/invoices/customer_loss_view.py).
 */
export type CustomerLossErrorCode =
  | "CUSTOMER_LOSS_DISABLED"
  | "CUSTOMER_LOSS_FORBIDDEN"
  | "CUSTOMER_LOSS_INVOICE_NOT_FOUND"
  | "CUSTOMER_LOSS_INVOICE_NOT_OPEN"
  | "CUSTOMER_LOSS_CURRENCY_UNSUPPORTED"
  | "CUSTOMER_LOSS_DEDUCTION_UNSUPPORTED"
  | "CUSTOMER_LOSS_INVOICE_NOT_BOOKED"
  | "CUSTOMER_LOSS_DOUBTFUL_NOT_BOOKED"
  | "CUSTOMER_LOSS_LEDGER_MISMATCH"
  | "CUSTOMER_LOSS_ALREADY_RESERVED"
  | "CUSTOMER_LOSS_EVIDENCE_REQUIRED"
  | "CUSTOMER_LOSS_EVIDENCE_NOT_FOUND"
  | "CUSTOMER_LOSS_NOT_WRITTEN_OFF"
  | "CUSTOMER_LOSS_RECOVERY_EXCEEDS"
  | "CUSTOMER_LOSS_RECOVERY_CASE_OPEN"
  | "CUSTOMER_LOSS_RECOVERY_NOT_BOOKED"
  | "CUSTOMER_LOSS_NO_FISCAL_PERIOD"
  | "CUSTOMER_LOSS_RACE"
  | "CUSTOMER_LOSS_RECORD_FAILED";

export interface VatShare {
  /** The output VAT account the invoice credited (2611, 2621, 2631, ...). */
  account: string;
  /** 25, 12 or 6. */
  rate: number;
  vat: number;
  /** The beskattningsunderlag the share belongs to (ruta 05). */
  base: number;
}

export interface PreviewLine {
  account_number: string;
  debit_amount: number;
  credit_amount: number;
}

export interface CustomerLossView {
  /** CUSTOMER_LOSS_ENABLED: the menu and every new decision. */
  enabled: boolean;
  menuVisible: boolean;
  invoiceStatus: string;
  accountingMethod: "accrual" | "cash";
  /** The invoice reached the ledger as a fordran. */
  booked: boolean;
  remaining: number;
  /** The befarad reserve still on 1519. */
  reserve: number;
  caseOpen: boolean;
  doubtful:
    | { available: true; reserve: number; vat: number; lines: PreviewLine[] }
    | { available: false; refusal: CustomerLossErrorCode };
  confirmed:
    | {
        available: true;
        amount: number;
        net: number;
        vat: number;
        shares: VatShare[];
        reserveReleased: number;
        /** null: never booked (kontantmetoden), no voucher. */
        lines: PreviewLine[] | null;
      }
    | { available: false; refusal: CustomerLossErrorCode };
  /**
   * On a written-off invoice: how much a recovery can still take, and the
   * other amounts that close the claim (what the invoice asked for, a
   * öresavrundning away: recoveryClosingAmounts). caseOpen: the collection
   * case is still open, so a payment straight to the company is not booked
   * here until the case is closed or withdrawn.
   */
  recovery: {
    available: boolean;
    left: number;
    closing: number[];
    booked: boolean;
    caseOpen: boolean;
  } | null;
  decisions: Array<{
    id: string;
    kind: string;
    entry_date: string;
    amount: number;
    net_amount: number;
    vat_amount: number;
    journal_entry_id: string | null;
    evidence_document_id: string | null;
    reason: string;
    annulled: boolean;
  }>;
}
