/**
 * The types the Autogiro routes answer with, of Accounted's src/lib/invoices/autogiro/service.ts and import-report.ts
 * (invoicing.web.08). The service itself runs in the API (api.invoices.autogiro_service, autogiro_report).
 */

export interface AutogiroSettings {
  customer_number: string;
  /** Digits only. */
  bankgiro: string;
}

export type MandateStatus = "pending" | "active" | "cancelled" | "rejected";
export type MandateSource = "register" | "notice" | "internet_bank" | "manual";

export interface AutogiroMandateRow {
  id: string;
  customer_id: string | null;
  payer_number: string;
  status: MandateStatus;
  source: MandateSource;
  payer_name: string | null;
  status_text: string | null;
  status_changed_on: string | null;
  created_at: string;
}

export type DebitStatus =
  | "sent"
  | "debited"
  | "failed"
  | "rejected"
  | "cancelled"
  | "refunded";

/** Why an autogiro invoice cannot go into a file now. */
export type DebitBlocker =
  | "mandate_not_active"
  | "reference_unusable"
  | "nothing_to_pay";

export interface DueAutogiroInvoice {
  invoice_id: string;
  invoice_number: string | null;
  customer_id: string | null;
  customer_name: string | null;
  payer_number: string;
  mandate_id: string | null;
  due_date: string;
  /** The day the invoice went out: its first delivery, else its invoice date. */
  notice_date: string;
  debit_date: string;
  amount: number;
  reference: string | null;
  blocker: DebitBlocker | null;
}
export interface AutogiroDebitRow {
  id: string;
  invoice_id: string;
  invoice_number: string | null;
  customer_name: string | null;
  payer_number: string;
  amount: number;
  debit_date: string;
  reference: string;
  status: DebitStatus;
  status_text: string | null;
  status_date: string | null;
  file_id: string | null;
}

export interface AutogiroFileRow {
  id: string;
  direction: "to_bankgirot" | "from_bankgirot";
  kind: string;
  filename: string | null;
  stored: boolean;
  summary: Record<string, unknown>;
  created_at: string;
}

export interface AutogiroOverview {
  settings: AutogiroSettings | null;
  mandates: Array<AutogiroMandateRow & { customer_name: string | null }>;
  due: DueAutogiroInvoice[];
  debits: AutogiroDebitRow[];
  files: AutogiroFileRow[];
}

export type AutogiroReportKind =
  | "payment_specification"
  | "mandate_notice"
  | "rejected_payments"
  | "internet_bank_mandates"
  | "mandate_register";

export interface AutogiroIssue {
  /** 1-based line number in the file; 0 for the file as a whole. */
  line: number;
  severity: "warning" | "error";
  message: string;
}

export interface AutogiroSettlementDeposit {
  bankgiro: string;
  bank_account: string | null;
  date: string;
  serial: string | null;
  amount: number;
  currency: "SEK";
  payments: Array<{
    kind: "payment";
    amount: number;
    payer_bankgiro: null;
    reference: string | null;
    reference_code: string;
    extra_references: string[];
    message: string | null;
    payer_name: string | null;
    payer_org_number: null;
    bgc_serial: null;
  }>;
}

export interface ReportDebitLine {
  payer_number: string | null;
  reference: string | null;
  amount: number;
  date: string | null;
  /** debited/failed: the outcome written; retry: Bankgirot tries again; unknown: no debit of ours fits. */
  outcome: "debited" | "failed" | "retry" | "rejected" | "refunded" | "unknown";
  invoice_number: string | null;
  status_text: string | null;
}

export interface ReportMandateLine {
  payer_number: string | null;
  payer_name: string | null;
  /** The status the mandate gets (null: unchanged). */
  status: MandateStatus | null;
  previous_status: MandateStatus | null;
  customer_id: string | null;
  customer_name: string | null;
  /** A customer was matched to a payer not linked before. */
  linked: boolean;
  status_text: string | null;
  /** Internet-bank mandates: the decision applied, or the default the page offers. */
  decision?: "approve" | "reject";
  /** Internet-bank mandates: whether the file carries what an answer needs (account and personnummer). */
  answerable?: boolean;
}

export interface AutogiroReportOutcome {
  kind: AutogiroReportKind;
  applied: boolean;
  /** The same file was read before: a payment specification only re-attaches its deposits. */
  repeat: boolean;
  sealed: boolean;
  issues: AutogiroIssue[];
  debits: ReportDebitLine[];
  mandates: ReportMandateLine[];
  settlement: AutogiroSettlementDeposit[];
  answer_file: { filename: string; content: string } | null;
  file_id: string | null;
}
