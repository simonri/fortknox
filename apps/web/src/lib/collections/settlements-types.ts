/**
 * The types settlements-ui.ts and the settlements view (Avräkningar) read, copied from Accounted's
 * src/lib/collections/{collected-payment-record,settlement-posting,settlements,settlements-view}.ts: the bodies of the settlements
 * routes. The services behind them are Python (services/api/src/api/invoices/collections_settlements*.py).
 */

export type CollectedPaymentStatus =
  | "pending"
  | "booked"
  | "needs_review"
  | "ignored";

export type SettlementStatus =
  | "received"
  | "booked"
  | "needs_mapping"
  | "failed"
  | "ignored";

export type SettlementLineKind =
  | "principal"
  | "interest_to_creditor"
  | "fee_to_creditor"
  | "cost_refund_to_creditor"
  | "agency_commission"
  | "agency_fee_vat"
  | "fee_charged_to_creditor"
  | "court_fee"
  | "supplier_invoice_setoff"
  | "excess_direct_payment"
  | "informational"
  | "unknown";

export type SettlementLineRecipient =
  | "creditor"
  | "agency"
  | "tax_authority"
  | "enforcement_authority"
  | "partner";

export interface SettlementListItem {
  id: string;
  providerSettlementRef: string;
  paymentDate: string;
  amount: number;
  currency: string;
  status: SettlementStatus;
  needsMappingReason: string | null;
  journalEntryId: string | null;
  bankReference: string | null;
  acknowledged: boolean;
  /** A person confirmed it is not a duplicate of a voucher booked by hand. */
  duplicateCleared: boolean;
  /** Why a person marked it as handled elsewhere (status ignored). */
  ignoredReason: string | null;
  /** The payout voucher as the books number it ("C12"), null while not booked. */
  voucher: string | null;
}

export interface CollectedPaymentListItem {
  id: string;
  caseId: string;
  invoiceId: string;
  paidAt: string;
  capitalPaid: number;
  toAgency: number;
  status: CollectedPaymentStatus;
  reviewReason: string | null;
  journalEntryId: string | null;
  settlementId: string | null;
  invoiceNumber: string | null;
  customerName: string | null;
  /** The payment's voucher as the books number it, null while not booked. */
  voucher: string | null;
}

export interface SettlementsOverview {
  /** The provider's display name (live connection first, else the latest one), null when none is known. */
  provider: string | null;
  settlements: SettlementListItem[];
  collectedPayments: CollectedPaymentListItem[];
}

export interface SettlementLineItem {
  position: number;
  kind: SettlementLineKind;
  inPayout: boolean;
  recipient: SettlementLineRecipient;
  amount: number;
  taxAmount: number;
  caseId: string | null;
  invoiceId: string | null;
  originalInvoiceIds: string[];
  providerType: string;
  accountNumber: string | null;
  vatAccountNumber: string | null;
  chosenByPerson: boolean;
  booked: boolean;
  /**
   * What a person must choose before the payout can book, set only while it
   * waits to be booked or for a person: 'vat' takes 2641 or 6062 (SETTLEMENT_VAT_CHOICES),
   * 'any' an account of the chart; null when the ledger placed the line.
   */
  needsAccount: "vat" | "any" | null;
  /** The fee line's own VAT needs 2641 or 6062 from a person (the payout has no VAT line of its own). */
  needsVatAccount: boolean;
  /** 'credit': adds to the payout (paid to the company); 'debit': deducted from it; null: never booked. */
  direction: "credit" | "debit" | null;
}

export interface SettlementDetail extends SettlementListItem {
  settlementDate: string | null;
  providerStatusOk: boolean;
  documentAttachmentId: string | null;
  /** For a possible duplicate: the voucher a bank row of the payout already sits on. */
  duplicateOf: { journalEntryId: string; voucher: string | null } | null;
  lines: SettlementLineItem[];
  /**
   * The voucher booking it would post now (accounts as recorded or planned),
   * while it waits to be booked and the ledger can place every line; null
   * otherwise. The same planner as the booking (previewSettlementVoucher).
   */
  voucherPreview:
    | { accountNumber: string; debit: number; credit: number }[]
    | null;
  /**
   * The voucher for the person to see before booking, also while it waits
   * only for their account choices: each row's account, or the line and
   * field whose choice fills it (the sheet shows the choice live, and the
   * row as waiting until it is made). Null while anything else holds the
   * payout. The same planner as voucherPreview; the staged operations keep
   * reading voucherPreview.
   */
  voucherDraft: SettlementVoucherDraftRow[] | null;
}

export interface SettlementVoucherDraftRow {
  accountNumber: string | null;
  waitsFor: { position: number; field: "account" | "vatAccount" } | null;
  debit: number;
  credit: number;
}
