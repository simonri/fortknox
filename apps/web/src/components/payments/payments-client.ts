import { type ApiFetchInit, apiFetch } from "@/lib/extensions/api-fetch";
import type { PaymentsReadiness } from "@/lib/payments/orders/readiness";
import type { VerificationState } from "@/lib/payments/orders/verification-state";

export type { VerificationState };

/**
 * The parts of Accounted's src/components/payments/payments-client.ts (banking.web.11's row) the settings read,
 * copied ahead with their TS bodies: the company's registered giro numbers (GET /api/payments/giro-numbers) by
 * tenancy.delta.04 for the payment accounts, and the availability, the company's verification (read and started),
 * the monthly usage and withIncludedPayments by tenancy.web.09 for BankPaymentsSettingsContent, and the creditor
 * lookup by parties.delta.03 for SupplierForm, and listPaymentOrders with the order fields the salary run page reads by
 * salary.delta.01, and remainingBankPayments, the salary run's pay-via-bank calls and approvePaymentOrders for
 * PaySalaryViaBankDialog by salary.web.05. The rest of the client (payment orders, batches, packs) comes with banking's port of the file.
 * Fortknox: the routes are the API's /payments/... through apiFetch; until banking serves them the reads fail, which
 * the settings treat as no picks (giro numbers) or show as the section's load-failed line (bank payments).
 */

export type CreditorLookupReason =
  | "premium_not_enabled"
  | "provider_refused"
  | "not_found"
  | "invalid_number"
  | "org_number_missing";

/** GET /payments/creditor-lookup with a giro: flat, `enabled` false means the installation never asks. */
export interface CreditorLookupResult {
  enabled: boolean;
  available: boolean;
  reason: CreditorLookupReason | null;
  creditor_name: string | null;
  /** With an OCR: whether the creditor accepts it; null when nothing was checked. */
  ocr_valid: boolean | null;
  warnings: Array<{ code: string; text: string | null }>;
}

export interface RegisteredGiroNumber {
  number: string;
  type: "bankgiro" | "plusgiro";
  name: string | null;
}

export interface CompanyGiroNumbersResult {
  enabled: boolean;
  available: boolean;
  reason: CreditorLookupReason | null;
  giro_numbers: RegisteredGiroNumber[];
}

/** A refused payments request: the response body and its status. */
export class PaymentsClientError extends Error {
  readonly body: unknown;
  readonly status: number;

  constructor(body: unknown, status: number) {
    super(`payments request failed (${status})`);
    this.name = "PaymentsClientError";
    this.body = body;
    this.status = status;
  }

  get code(): string | null {
    const code = (this.body as { error?: { code?: unknown } } | null)?.error
      ?.code;
    return typeof code === "string" ? code : null;
  }
}

/** Accounted's send(): a JSON body sets the content type; a refusal throws with the body and status. */
async function send<T>(input: string, init?: ApiFetchInit): Promise<T> {
  const res = await apiFetch(input, {
    ...init,
    headers: {
      ...(init?.body ? { "Content-Type": "application/json" } : {}),
      ...(init?.headers ?? {}),
    },
  });
  let body: unknown = null;
  try {
    body = await res.json();
  } catch {
    body = null;
  }
  if (!res.ok) throw new PaymentsClientError(body, res.status);
  return (body as { data: T }).data;
}

export function fetchCompanyGiroNumbers(): Promise<CompanyGiroNumbersResult> {
  return send<CompanyGiroNumbersResult>("/payments/giro-numbers");
}

export interface PayableAccount {
  id: string;
  name: string | null;
  ledger_account: string;
  iban: string | null;
  /** The bank behind the account, for its mark and the signing step. */
  bank_name: string | null;
  payable: boolean;
  reason:
    | "account_disabled"
    | "not_sek"
    | "iban_missing"
    | "bank_unknown"
    | "bank_not_supported"
    | null;
  /** private for the owner's personal agreement (no verification asked at signing), else corporate. Absent from servers before it. */
  account_context?: "private" | "corporate";
  /** The company's primary bank account, which a skattekonto inbetalning is booked against. Absent from servers before it. */
  is_primary?: boolean;
}

export interface PaymentsAvailability {
  available: boolean;
  /** Why not, when available is false: no_provider, not_in_pilot, sandbox, or subscription (upgrade to pay through the bank). */
  reason: "no_provider" | "not_in_pilot" | "subscription" | "sandbox" | null;
  provider: string | null;
  accounts: PayableAccount[];
  /** The person has a BankID login on file, so signing needs no typed personnummer. */
  signer_known: boolean;
  /** Where the company's verification stands; null when payments are not open or it could not be read. Absent from servers before it. */
  verification?: CompanyVerification | null;
  /** What stands between the company and a signed payment (lib/payments/orders/readiness). Absent from servers before it. */
  readiness?: PaymentsReadiness;
}

/** GET /api/payments/verification: the provider's answer and where the verification stands (lib/payments/orders/verification-state). */
export interface CompanyVerification {
  status: "valid" | "invalid" | "unknown";
  valid_until: string | null;
  state: VerificationState;
  /** ISO instant the current form link runs out; null without a link. */
  link_expires_at: string | null;
  checked_at: string | null;
}

/** POST /api/payments/verification: a fresh form link, valid 24 hours. Shown or handed over once; never stored by the browser. */
export interface StartedVerification {
  url: string;
  expires_at: string;
  state: VerificationState;
}

/** Bank payments sent and accounts used in a month, against the monthly cap (GET /api/payments/usage). */
export interface BankPaymentsUsage {
  period: string;
  payments_sent: number;
  accounts_used: number;
  /** What the month includes; also the cap unless extra payments are billed. */
  included_payments: number;
  included_accounts: number;
  /** The hard stop. Absent from servers before usage billing (then included_payments). */
  cap_payments?: number;
  /** Whether payments above included_payments can be accepted at unit_price_ore. */
  extra_offered?: boolean;
  /** Whether an admin accepted them: payments above included_payments are billed instead of refused. */
  billed_above_included?: boolean;
  /** Whether more would be offered with a subscription of its own: the company has none. */
  subscription_required?: boolean;
  /** Whether more will be offered once the company's subscription, started during the trial, has its first charge. */
  subscription_starting?: boolean;
  /** Öre exkl. moms per payment above included_payments. */
  unit_price_ore?: number;
  /** Payments the month still takes. Absent from servers before the cap. */
  remaining_payments?: number;
  extra_payments: number;
  extra_accounts: number;
}

export function fetchBankPaymentsUsage(
  period?: string,
): Promise<BankPaymentsUsage> {
  return send<BankPaymentsUsage>(
    period
      ? `/payments/usage?period=${encodeURIComponent(period)}`
      : "/payments/usage",
  );
}

/** What the month still takes, from a usage answer of any server version. */
export function remainingBankPayments(usage: BankPaymentsUsage): number {
  return (
    usage.remaining_payments ??
    Math.max(0, usage.included_payments - usage.payments_sent)
  );
}

/** A usage read before packs were bought, with the cap they raised it to (null stays null). */
export function withIncludedPayments(
  usage: BankPaymentsUsage | null,
  included: number,
): BankPaymentsUsage | null {
  if (!usage) return null;
  return {
    ...usage,
    included_payments: included,
    remaining_payments: Math.max(0, included - usage.payments_sent),
    extra_payments: Math.max(0, usage.payments_sent - included),
  };
}

/** What POST /api/billing/payment-packs answers: the cap now, and a decrease waiting for the period end. */
export interface PaymentPacksSet {
  included_payments: number;
  scheduled: { packs: number; at: string } | null;
}

export type PaymentOrderStatus =
  | "draft"
  | "approved"
  | "submitted"
  | "awaiting_signature"
  | "awaiting_second_signer"
  | "accepted"
  | "executed"
  | "rejected"
  | "failed"
  | "cancelled";

/** A payment_orders row as GET /payments/orders lists it (the fields the salary run page reads; the rest comes with banking's port). */
export interface PaymentOrder {
  id: string;
  /** The salary run and employee a salary payment pays; null for every other payment. */
  salary_run_id: string | null;
  employee_id: string | null;
  status: PaymentOrderStatus;
  amount: number;
  currency: string;
  requested_execution_date: string;
  payee_name: string;
}

export function listPaymentOrders(
  params: {
    status?: PaymentOrderStatus[];
    supplierInvoiceId?: string;
    salaryRunId?: string;
  } = {},
): Promise<PaymentOrder[]> {
  const search = new URLSearchParams();
  if (params.status?.length) search.set("status", params.status.join(","));
  if (params.supplierInvoiceId)
    search.set("supplier_invoice_id", params.supplierInvoiceId);
  if (params.salaryRunId) search.set("salary_run_id", params.salaryRunId);
  const query = search.toString();
  return send<PaymentOrder[]>(`/payments/orders${query ? `?${query}` : ""}`);
}

export interface SalaryBankPaymentWarning {
  code: "after_payday" | "date_moved";
  payday?: string;
  from?: string;
  to?: string;
}

/** The dry run of a salary run paid through the bank: who is paid what, from where and when. */
export interface SalaryBankPaymentPreview {
  salary_run_id: string;
  period: string;
  payment_date: string | null;
  cash_account_id: string;
  debtor: { bank_name: string | null; bic: string | null };
  currency: string;
  requested_execution_date: string;
  /** The day asked for when it was no banking day the bank takes. */
  date_moved_from: string | null;
  /** The message each employee sees on the payment. */
  reference: string;
  payees: Array<{
    employee_id: string;
    name: string;
    masked_account: string;
    amount: number;
    known_account: boolean;
  }>;
  total: number;
  zero_payouts: number;
  /** Employees whose payment is already approved, at the bank or executed: left out. */
  in_payment: number;
  /** Drafts of the run nobody approved, replaced by this preparation. */
  replaces_drafts: number;
  /** Set when the person must confirm the salaries were not paid another way (a paid or booked run, or a payment file). */
  confirmation_required: {
    status: string;
    payment_file_generated_at: string | null;
  } | null;
  /**
   * A correction run (rättelsekörning): every amount is the difference against
   * the run it corrects, and an employee it overpaid is left out and named here.
   */
  correction: {
    corrects_run_id: string;
    overpaid: Array<{ employee_id: string; name: string; amount: number }>;
  } | null;
  warnings: SalaryBankPaymentWarning[];
}

export interface PreparedSalaryBankPayment {
  orders: PaymentOrder[];
  replaced_draft_ids: string[];
  warnings: SalaryBankPaymentWarning[];
  total: number;
}

export interface SalaryBankPaymentInput {
  salaryRunId: string;
  cashAccountId: string;
  executionDate: string | null;
  confirmedUnpaid: boolean;
}

function salaryBankPaymentBody(input: SalaryBankPaymentInput, dryRun: boolean) {
  return JSON.stringify({
    cash_account_id: input.cashAccountId,
    execution_date: input.executionDate,
    confirmed_unpaid: input.confirmedUnpaid,
    ...(dryRun ? { dry_run: true } : {}),
  });
}

/** The dry run of paying a salary run through the bank: every rule, nothing written. The dialog's preview. */
export function previewSalaryBankPayment(
  input: SalaryBankPaymentInput,
): Promise<SalaryBankPaymentPreview> {
  return send<SalaryBankPaymentPreview>(
    `/salary/runs/${input.salaryRunId}/payment/pay-via-bank`,
    {
      method: "POST",
      body: salaryBankPaymentBody(input, true),
    },
  );
}

/** One draft payment per employee with a payout, to be approved and signed like supplier payments. */
export function prepareSalaryBankPayment(
  input: SalaryBankPaymentInput,
): Promise<PreparedSalaryBankPayment> {
  return send<PreparedSalaryBankPayment>(
    `/salary/runs/${input.salaryRunId}/payment/pay-via-bank`,
    {
      method: "POST",
      body: salaryBankPaymentBody(input, false),
    },
  );
}

export function approvePaymentOrders(input: {
  orderIds: string[];
  confirmedPayeeInvoiceIds: string[];
}): Promise<{ approved: string[] }> {
  return send<{ approved: string[] }>("/payments/orders/approve", {
    method: "POST",
    body: JSON.stringify({
      order_ids: input.orderIds,
      confirmed_payee_invoice_ids: input.confirmedPayeeInvoiceIds,
    }),
  });
}

export function fetchPaymentsAvailability(): Promise<PaymentsAvailability> {
  return send<PaymentsAvailability>("/payments/availability");
}

/** `refresh` asks the provider even when the stored answer is fresh: the poll while a form is open. */
export function fetchCompanyVerification(
  options: { refresh?: boolean } = {},
): Promise<CompanyVerification> {
  return send<CompanyVerification>(
    options.refresh
      ? "/payments/verification?refresh=1"
      : "/payments/verification",
  );
}

/** `handoff` when the link is for a firmatecknare (mailed or copied for them): the state then reads awaiting_signatory. */
export function startCompanyVerification(
  options: { handoff?: boolean } = {},
): Promise<StartedVerification> {
  return send<StartedVerification>("/payments/verification", {
    method: "POST",
    body: JSON.stringify({ handoff: options.handoff === true }),
  });
}

/** Whether the premium lookups are switched on, without asking anything: the probe form of the route. */
export async function probeCreditorLookup(): Promise<boolean> {
  const answer = await send<{ enabled: boolean }>("/payments/creditor-lookup");
  return answer.enabled === true;
}

export function lookupCreditorName(input: {
  giro: string;
  type: "bankgiro" | "plusgiro";
  ocr?: string | null;
  invoiceRef?: string | null;
}): Promise<CreditorLookupResult> {
  const search = new URLSearchParams({ giro: input.giro, type: input.type });
  if (input.ocr) search.set("ocr", input.ocr);
  else if (input.invoiceRef) search.set("invoice_ref", input.invoiceRef);
  return send<CreditorLookupResult>(
    `/payments/creditor-lookup?${search.toString()}`,
  );
}
