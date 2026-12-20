/**
 * Stub of the plan types of Accounted's src/lib/operations/inkorg-one-click.ts (agent.api.21): what GET
 * /inkorg/items/{id}/booking-plan answers as `plan`, as the Inkorg's focus view reads it (use-booking-plan.ts,
 * FocusStage, FocusDecision). Types only, copied as the TS has them; the planner itself is the API's.
 * PurchaseCategoryCode is typed as a string until purchasing ports purchase-categories.ts. agent replaces this file
 * when its web side needs more of the module. Row: docs/port/manifest/stubs/documents.csv.
 */
import type { ReverseChargeKind } from "@/lib/bookkeeping/vat-entries";
import type {
  SellerRegion,
  SupplierTypeForRegion,
} from "@/lib/vat/seller-country";

export type OneClickForm = "direct" | "register" | "register_and_settle";

export type OneClickAsk = "category" | "seller_country" | "editor";

export type OneClickReason =
  // A form, nothing asked.
  | "receipt"
  | "linked"
  | "paid_by_receipt"
  | "paid_at_purchase"
  | "paid_later"
  | "paid_package_off"
  | "unpaid"
  // Something asked.
  | "no_category"
  | "seller_country_unknown"
  | "goods_abroad"
  | "exception_abroad"
  | "unknown_nature_abroad"
  | "foreign_vat"
  | "foreign_vat_unknown_country"
  | "swedish_vat_number_abroad"
  | "not_vat_registered_abroad"
  | "vat_exceeds_rate"
  | "mixed_rates"
  | "vat_rate_unknown"
  | "foreign_currency_vat"
  | "amount_mismatch"
  | "no_amount"
  | "no_kronor_amount"
  | "not_money_out"
  | "fx_rate_missing"
  | "missing_invoice_number"
  | "missing_invoice_date"
  | "missing_due_date"
  | "missing_supplier_name"
  | "supplier_type_mismatch"
  | "payment_reference_reused"
  | "limited_deduction"
  | "possible_asset"
  | "possible_domestic_reverse_charge"
  // The company switched one click off, or the counterpart's rule always asks.
  | "review_required"
  // No one-click answer for this item.
  | "no_bank_row"
  | "credit_note"
  | "own_invoice"
  | "not_read"
  | "cash_method_unpaid"
  | "package_off_unpaid";

export interface OneClickLine {
  account_number: string;
  debit_amount: number;
  credit_amount: number;
  description: string;
}

export type OneClickVat =
  | { kind: "none" }
  /** Ingående moms from the document. */
  | { kind: "input"; amount: number; rates: number[] }
  /** Not VAT-registered: the seller's VAT is part of the cost. */
  | { kind: "cost"; amount: number }
  | { kind: "reverse_charge"; rcKind: ReverseChargeKind; rate: number };

/** A supplier card created from the reading, in CreateSupplierSchema's words. */
export interface OneClickSupplierCreate {
  name: string;
  supplier_type: SupplierTypeForRegion;
  org_number?: string;
  vat_number?: string;
  address_line1?: string;
  country?: string;
  iban?: string;
  bic?: string;
  bankgiro?: string;
  plusgiro?: string;
}

/** One supplier-invoice line as POST /items/:id/convert takes it. */
export interface OneClickInvoiceItem {
  description: string;
  amount: number;
  account_number: string;
  vat_rate: number;
  reverse_charge_rate?: number;
}

/** The supplier invoice a register path registers: the convert body without its supplier. */
export interface OneClickInvoiceBody {
  supplier_invoice_number: string;
  invoice_date: string;
  due_date: string;
  currency: string;
  exchange_rate?: number;
  reverse_charge: boolean;
  reverse_charge_kind?: "eu_services";
  vat_treatment?: "reverse_charge";
  payment_reference?: string;
  /** The document's VAT per rate, booked as stated (lib/vat/document-vat.ts). */
  vat_breakdown?: Array<{ vat_rate: number; vat_amount: number }>;
  items: OneClickInvoiceItem[];
}

export interface OneClickPlan {
  form: OneClickForm | null;
  /** The date of `lines`: the one verifikat, or the registration. */
  entryDate: string | null;
  /** register_and_settle: the day the payment is booked, the bank row's. */
  paymentDate: string | null;
  /** Balanced, in kronor; empty when nothing can be proposed (no category, no amount). */
  lines: OneClickLine[];
  transactionId: string | null;
  supplier: { id: string } | { create: OneClickSupplierCreate } | null;
  vat: OneClickVat;
  ask: OneClickAsk | null;
  reason: OneClickReason;
  category: string | null;
  costAccount: string | null;
  seller: { country: string | null; region: SellerRegion | null };
  /** register and register_and_settle: the supplier invoice, as built here. */
  invoice: OneClickInvoiceBody | null;
}
