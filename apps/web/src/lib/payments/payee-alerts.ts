// Port of Accounted's src/lib/payments/payee-alerts.ts (banking.api.17), the view shape only, for the web (banking.web.10).
import type {
  PayeeAlert,
  PayeeChangeKind,
  PayeeDecision,
  PayeeHold,
} from "./payee-change";

export interface InvoicePayeeView {
  supplier_invoice_id: string;
  supplier_id: string;
  supplier_name: string;
  kind: PayeeChangeKind;
  alert: PayeeAlert | null;
  decision: PayeeDecision | null;
  hold: PayeeHold | null;
  old_payee: string | null;
  new_payee: string | null;
  /** The giro the invoice states, for a Bankgiro lookup of the registered name; null for an account or IBAN. */
  new_payee_key: string | null;
  last_decision: {
    decision: PayeeDecision;
    decided_at: string;
    note: string | null;
  } | null;
  /** Whether a payment could reach the invoice at all (unpaid, not a credit note). */
  payable: boolean;
}
