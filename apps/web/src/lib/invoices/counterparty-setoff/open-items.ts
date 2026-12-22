// Fortknox: web copy of the response types of Accounted's src/lib/invoices/counterparty-setoff/open-items.ts and plan.ts (invoicing.api.22), copied by parties.delta.01 for CounterpartyRoleLink.
export type SetoffIneligibleReason =
  | "credit_note"
  | "not_open"
  | "currency"
  | "deduction"
  | "not_booked"
  | "no_party"
  | "collection_open"
  | "payment_in_flight";

export interface CounterpartyReceivable {
  invoice_id: string;
  customer_id: string | null;
  number: string | null;
  invoice_date: string;
  due_date: string | null;
  currency: string;
  total: number;
  remaining_amount: number;
  status: string;
  setoff_eligible: boolean;
  ineligible_reason: SetoffIneligibleReason | null;
}

export interface CounterpartyPayable {
  supplier_invoice_id: string;
  supplier_id: string | null;
  number: string | null;
  arrival_number: number | null;
  invoice_date: string;
  due_date: string | null;
  currency: string;
  total: number;
  remaining_amount: number;
  status: string;
  setoff_eligible: boolean;
  ineligible_reason: SetoffIneligibleReason | null;
}

export interface CounterpartyTotal {
  currency: string;
  /** What they owe us. */
  receivable: number;
  /** What we owe them. */
  payable: number;
  /** receivable - payable: above zero they pay us, below zero we pay them. */
  net: number;
  direction: "they_pay" | "we_pay" | "settled";
}

export interface CounterpartySetoffRow {
  setoff_id: string;
  setoff_date: string;
  amount: number;
  status: "booked" | "reversed";
  invoice_id: string;
  supplier_invoice_id: string;
  journal_entry_id: string;
  note: string | null;
}

export interface CounterpartyBalance {
  party: { party_id: string; name: string; org_number: string | null };
  customers: Array<{ customer_id: string; name: string }>;
  suppliers: Array<{ supplier_id: string; name: string }>;
  receivables: CounterpartyReceivable[];
  payables: CounterpartyPayable[];
  totals: CounterpartyTotal[];
  setoffs: CounterpartySetoffRow[];
}
