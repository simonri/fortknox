import { useQuery } from "@tanstack/react-query";
import type { FormLine } from "@/components/bookkeeping/JournalEntryForm";
import { apiFetch } from "@/lib/extensions/api-fetch";
import type {
  DeductionType,
  EntityType,
  Invoice,
  InvoiceItem,
  VatTreatment,
} from "@/types";

/**
 * Web side of Accounted's src/lib/invoices/editor/voucher-preview.ts (invoicing.api.05; the browser part ported by
 * invoicing.web.04). The verifikation the editor's send confirm shows before anything exists: the same proposal
 * SendInvoiceDialog shows for a saved draft (proposeSendLines), fed from the form instead of a stored invoice. Display
 * only: the send route books through the generator.
 *
 * Fortknox: proposeDraftSendLines runs in the API (api.invoices.editor_voucher_preview, parity-pinned) behind POST
 * /invoices/editor/voucher-preview, so the browser does not carry a second copy of the bookkeeping line generator
 * (lib/bookkeeping/invoice-lines and its dimension, VAT and öre helpers). The confirm reads it through
 * useDraftSendLines; until the answer lands the voucher shows nothing (DECISIONS invoicing.web.04).
 * proposeCreditNoteSendLines, the credit page's (web.06), runs there too: POST
 * /invoices/editor/credit-note-voucher-preview, read through useCreditNoteSendLines.
 */

export interface DraftVoucherItem {
  line_type?: "product" | "text" | null;
  quantity?: number | null;
  unit_price?: number | null;
  discount_percent?: number | null;
  vat_rate?: number | null;
  deduction_type?: DeductionType | null;
  work_type?: string | null;
  /** The line's own posting account (an article's or the Konto strip's). */
  revenue_account?: string | null;
  /** Periodisering: the line credits the interim account instead of revenue. */
  accrual_period_start?: string | null;
  accrual_period_end?: string | null;
  accrual_balance_account?: string | null;
  /** The line's dimensions, merged over the invoice's on its revenue line. */
  dimensions?: Record<string, string> | null;
}

/** What the send books: its verifikat, and the dates of the periodisering entries it books besides it. */
export interface DraftSendVoucher {
  lines: FormLine[];
  accrualDates: string[];
}

export interface DraftCashLine {
  account_number: string;
  debit_amount: number;
  credit_amount: number;
}

export interface DraftVoucherInput {
  invoiceNumber: string | null;
  /** The form's invoice date: a deferral never dissolves before it. */
  invoiceDate: string;
  currency: string;
  /** The invoice's header treatment (the customer's VAT rule). */
  vatTreatment: VatTreatment;
  /** A non-momsregistrerad seller charges no VAT: every rate is 0. */
  vatRegistered: boolean;
  /** The rate a line without one falls back to (the customer default). */
  defaultVatRate: number;
  items: DraftVoucherItem[];
  defaultDimensions?: Record<string, string> | null;
  entityType: EntityType;
}

/**
 * Proposed lines, or [] when there is nothing to show: no priced rows, or a
 * foreign currency (the SEK amounts need the rate the send fetches; the
 * dialog says so instead of showing kronor it cannot know). With them
 * draftAccrualEntryDates, the dates of the periodisering entries the send
 * books after the verifikat, in date order.
 */
export async function proposeDraftSendLines(
  input: DraftVoucherInput,
): Promise<DraftSendVoucher> {
  if (input.currency !== "SEK") return { lines: [], accrualDates: [] };
  const response = await apiFetch("/invoices/editor/voucher-preview", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  if (!response.ok) return { lines: [], accrualDates: [] };
  const payload = (await response.json()) as {
    data?: FormLine[];
    accrual_dates?: string[];
  };
  return {
    lines: payload.data ?? [],
    accrualDates: payload.accrual_dates ?? [],
  };
}

/** proposeDraftSendLines for the open confirm: null while there is no input or the answer has not landed. */
export function useDraftSendLines(
  input: DraftVoucherInput | null,
): DraftSendVoucher | null {
  const query = useQuery({
    queryKey: ["invoice-editor", "voucher-preview", input],
    queryFn: () => proposeDraftSendLines(input as DraftVoucherInput),
    enabled: input !== null,
    staleTime: Number.POSITIVE_INFINITY,
    retry: false,
  });
  return input === null ? null : (query.data ?? null);
}

/**
 * The kontantfaktura's one verifikat (crm#1281), shown by the editor's
 * "Redan betald" confirm before anything exists: the payment account debit
 * against revenue and output VAT, from the generator the payment at issue
 * books with. [] under the same conditions as proposeDraftSendLines.
 * `options.deferDeductionShare` as the payment passes it: true for a
 * kontantmetod company (a ROT/RUT invoice's two steps).
 */
export async function proposeDraftCashLines(
  input: DraftVoucherInput,
  settlementAccountNumber: string,
  options: { deferDeductionShare?: boolean } = {},
): Promise<DraftCashLine[]> {
  if (input.currency !== "SEK") return [];
  const response = await apiFetch("/invoices/editor/cash-voucher-preview", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...input, settlementAccountNumber, ...options }),
  });
  if (!response.ok) return [];
  const payload = (await response.json()) as { data?: DraftCashLine[] };
  return payload.data ?? [];
}

/** proposeDraftCashLines for the open confirm: null without an input or an account, or until the answer lands. */
export function useDraftCashLines(
  input: DraftVoucherInput | null,
  settlementAccountNumber: string,
  options: { deferDeductionShare?: boolean },
): DraftCashLine[] | null {
  const enabled = input !== null && settlementAccountNumber !== "";
  const query = useQuery({
    queryKey: [
      "invoice-editor",
      "cash-voucher-preview",
      input,
      settlementAccountNumber,
      options.deferDeductionShare,
    ],
    queryFn: () =>
      proposeDraftCashLines(
        input as DraftVoucherInput,
        settlementAccountNumber,
        options,
      ),
    enabled,
    staleTime: Number.POSITIVE_INFINITY,
    retry: false,
  });
  return enabled ? (query.data ?? null) : null;
}

export interface CreditNoteVoucherInput {
  original: Invoice & { items: InvoiceItem[] };
  options: { entityType: EntityType; today: string };
}

/**
 * The reversal the credit page's confirm shows: the kreditfaktura POST
 * /api/invoices creates for this invoice (buildCreditNoteFields and
 * buildCreditNoteItem, the same derivation as the create route and the
 * credit preview), proposed the way SendInvoiceDialog proposes it for a
 * saved credit note. [] when it cannot be stated in kronor before it exists
 * (a foreign-currency original without its rate) or the original has no
 * number to refer to.
 */
export async function proposeCreditNoteSendLines(
  original: Invoice & { items: InvoiceItem[] },
  options: { entityType: EntityType; today: string },
): Promise<FormLine[]> {
  const response = await apiFetch(
    "/invoices/editor/credit-note-voucher-preview",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ original, ...options }),
    },
  );
  if (!response.ok) return [];
  const payload = (await response.json()) as { data?: FormLine[] };
  return payload.data ?? [];
}

/** proposeCreditNoteSendLines for the open confirm: null while there is no input or the answer has not landed. */
export function useCreditNoteSendLines(
  input: CreditNoteVoucherInput | null,
): FormLine[] | null {
  const query = useQuery({
    queryKey: ["invoice-credit", "voucher-preview", input],
    queryFn: () =>
      proposeCreditNoteSendLines(
        (input as CreditNoteVoucherInput).original,
        (input as CreditNoteVoucherInput).options,
      ),
    enabled: input !== null,
    staleTime: Number.POSITIVE_INFINITY,
    retry: false,
  });
  return input === null ? null : (query.data ?? null);
}
