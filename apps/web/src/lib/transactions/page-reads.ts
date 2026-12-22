/**
 * The transactions page's browser reads that ran through supabase-js (banking.web.02). Each answers the
 * `{ data | count, error }` pair the PostgREST query resolved to, so the ported components keep their branches;
 * the API scopes them to the active company, the company the components passed as `company_id`.
 *
 * - countBankSyncRowsSince: BankSyncSinceLastVisit's head count, GET /transactions/bank-sync-count.
 * - fetchBankConnectionStatus: BankSyncStatusChip's bank_connections select, GET /bank-connections/status.
 * - the page's own reads (the list window, the pending backlog and count, the match hints, the expense claims, the
 *   underlag-status reads, the invoice references) and its dialogs' (the sync button's
 *   connections, the bulk dialog's templates, the invoice and supplier-invoice pickers), below.
 *
 * A network failure or a non-2xx answer resolves with `error` set, as supabase-js resolved (never rejected).
 */
import { apiFetch } from "@/lib/extensions/api-fetch";
import type { GiroRegisterSource } from "./giro-counterparty";

export interface PageReadError {
  message: string;
}

async function readJson<T>(
  path: string,
): Promise<{ body: T | null; error: PageReadError | null }> {
  try {
    const res = await apiFetch(path);
    const body = (await res.json().catch(() => null)) as
      | (T & { error?: string })
      | null;
    if (!res.ok || !body) {
      return {
        body: null,
        error: { message: body?.error ?? `HTTP ${res.status}` },
      };
    }
    return { body, error: null };
  } catch (e) {
    return {
      body: null,
      error: { message: e instanceof Error ? e.message : String(e) },
    };
  }
}

export async function countBankSyncRowsSince(
  since: string,
): Promise<{ count: number | null; error: PageReadError | null }> {
  const { body, error } = await readJson<{ count: number }>(
    `/transactions/bank-sync-count?since=${encodeURIComponent(since)}`,
  );
  return { count: body?.count ?? null, error };
}

export interface BankConnectionStatusRow {
  id: string;
  status: string;
  last_synced_at: string | null;
  consent_expires: string | null;
}

export async function fetchBankConnectionStatus(): Promise<{
  data: BankConnectionStatusRow[] | null;
  error: PageReadError | null;
}> {
  const { body, error } = await readJson<{ data: BankConnectionStatusRow[] }>(
    "/bank-connections/status",
  );
  return { data: body?.data ?? null, error };
}

// ── The page's own reads and its dialogs' (api.transactions.page_reads) ──────────────────────────────────────────

/** `{ data, error }` as supabase-js resolved a select. */
export interface PageRead<T> {
  data: T | null;
  error: PageReadError | null;
}

async function send<T>(
  path: string,
  init: { method?: "GET" | "POST"; json?: unknown } = {},
): Promise<{ body: T | null; error: PageReadError | null }> {
  if (!init.json) return readJson<T>(path);
  try {
    const res = await apiFetch(path, {
      method: init.method ?? "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(init.json),
    });
    const body = (await res.json().catch(() => null)) as
      | (T & { error?: string })
      | null;
    if (!res.ok || !body) {
      return {
        body: null,
        error: { message: body?.error ?? `HTTP ${res.status}` },
      };
    }
    return { body, error: null };
  } catch (e) {
    return {
      body: null,
      error: { message: e instanceof Error ? e.message : String(e) },
    };
  }
}

async function dataRead<T>(path: string, json?: unknown): Promise<PageRead<T>> {
  const { body, error } = await send<{ data: T }>(path, { json });
  return { data: body?.data ?? null, error };
}

/**
 * The window / load-more query: TRANSACTION_LIST_SELECT newest first (date desc, id asc), `.range(offset,
 * offset + limit - 1)`, narrowed to the period when `bounds` is set.
 */
export function fetchTransactionWindow<T>(opts: {
  offset: number;
  limit: number;
  bounds?: { start: string; end: string } | null;
}): Promise<PageRead<T[]>> {
  const q = new URLSearchParams({
    offset: String(opts.offset),
    limit: String(opts.limit),
  });
  if (opts.bounds) {
    q.set("start", opts.bounds.start);
    q.set("end", opts.bounds.end);
  }
  return dataRead<T[]>(`/transactions/page-window?${q.toString()}`);
}

/** Every pending row (fetchAllRows over the inbox predicate). Rejects on failure, as fetchAllRows threw. */
export async function fetchPendingTransactionRows<T>(): Promise<T[]> {
  const { data, error } = await dataRead<T[]>("/transactions/pending-rows");
  if (error || !data) throw new Error(error?.message ?? "pending rows");
  return data;
}

/**
 * Every ignored row of the period (or of all years), newest first: what Alla → Ignorerade lists past the window
 * (crm#1612). Rejects on failure, as fetchAllRows threw.
 */
export async function fetchIgnoredTransactionRows<T>(
  bounds?: { start: string; end: string } | null,
): Promise<T[]> {
  const q = bounds ? `?${new URLSearchParams(bounds).toString()}` : "";
  const { data, error } = await dataRead<T[]>(`/transactions/ignored-rows${q}`);
  if (error || !data) throw new Error(error?.message ?? "ignored rows");
  return data;
}

/** The head count of every bank row the company has, in any year (`{ count }`; null on failure). */
export async function countTransactions(): Promise<{
  count: number | null;
  error: PageReadError | null;
}> {
  const { body, error } = await readJson<{ count: number }>(
    "/transactions/row-count",
  );
  return { count: body?.count ?? null, error };
}

/** loadGiroRegister's three reads (lib/transactions/giro-register): nothing on file when the request itself fails. */
export async function fetchGiroRegisterSource(): Promise<GiroRegisterSource> {
  const { data } = await dataRead<GiroRegisterSource>(
    "/transactions/giro-register",
  );
  return data ?? { own: [], suppliers: [] };
}

export interface PotentialMatchReads<I, S, J, R> {
  invoices: PageRead<I[]>;
  supplier_invoices: PageRead<S[]>;
  journal_entries: PageRead<J[]>;
  rot_rut_payout_requests: PageRead<R[]>;
}

/** fetchPotentialMatches' four reads in one round trip, each with its own error, as the page judged them. */
export async function fetchPotentialMatchReads<I, S, J, R>(input: {
  invoiceIds: string[];
  supplierInvoiceIds: string[];
  journalEntryIds: string[];
  rotRut: boolean;
}): Promise<PotentialMatchReads<I, S, J, R>> {
  const { body, error } = await send<PotentialMatchReads<I, S, J, R>>(
    "/transactions/potential-matches",
    {
      json: {
        invoice_ids: input.invoiceIds,
        supplier_invoice_ids: input.supplierInvoiceIds,
        journal_entry_ids: input.journalEntryIds,
        rot_rut: input.rotRut,
      },
    },
  );
  if (body) return body;
  const failed = { data: null, error };
  return {
    invoices: failed,
    supplier_invoices: failed,
    journal_entries: failed,
    rot_rut_payout_requests: input.rotRut
      ? failed
      : { data: null, error: null },
  };
}

/** Every registered expense claim that waits for a payout (listExpenseClaimsAwaitingPayout); rejects on failure. */
export async function fetchRegisteredExpenseClaims<T>(): Promise<T[]> {
  const { data, error } = await dataRead<T[]>(
    "/transactions/registered-expense-claims",
  );
  if (error || !data) throw new Error(error?.message ?? "expense claims");
  return data;
}

export interface UnderlagStatusReads {
  entries: { id: string; source_type: string | null }[];
  documents: { journal_entry_id: string | null }[];
  supplier_invoices: {
    registration_journal_entry_id: string | null;
    payment_journal_entry_id: string | null;
    document: { journal_entry_id: string | null } | null;
  }[];
  supplier_invoice_payments: {
    journal_entry_id: string | null;
    supplier_invoice: {
      document_id: string | null;
      document: { journal_entry_id: string | null } | null;
    } | null;
  }[];
  exempt: { journal_entry_id: string }[];
}

/** The five underlag-status reads for one chunk of verifikat ids; null on any failure. */
export async function fetchUnderlagStatusReads(
  journalEntryIds: string[],
): Promise<UnderlagStatusReads | null> {
  const { body, error } = await send<UnderlagStatusReads>(
    "/transactions/underlag-status-reads",
    { json: { journal_entry_ids: journalEntryIds } },
  );
  return error ? null : body;
}

/** getInvoiceReferencesForJournalEntries as a Map; throws on failure, as the lib did. */
export async function getInvoiceReferencesForJournalEntries(
  journalEntryIds: string[],
): Promise<Map<string, string[]>> {
  const { data, error } = await dataRead<Record<string, string[]>>(
    "/transactions/invoice-references",
    { journal_entry_ids: journalEntryIds },
  );
  if (error || !data) throw new Error(error?.message ?? "invoice references");
  return new Map(Object.entries(data));
}

export interface BankSyncConnectionRow {
  id: string;
  bank_name: string;
  status: string;
  provider: string;
  last_synced_at: string | null;
}

/** BankSyncNowButton's connection list. */
export function fetchBankSyncConnections(): Promise<
  PageRead<BankSyncConnectionRow[]>
> {
  return dataRead<BankSyncConnectionRow[]>("/bank-connections/sync-list");
}

/** BulkBookDialog's two reads: the library templates and the company's hidden ids, each judged alone. */
export async function fetchBulkBookTemplates<T>(): Promise<{
  templates: PageRead<T[]>;
  hidden: PageRead<{ template_id: string }[]>;
}> {
  const { body, error } = await send<{
    templates: PageRead<T[]>;
    hidden: PageRead<{ template_id: string }[]>;
  }>("/transactions/bulk-book-templates");
  return (
    body ?? {
      templates: { data: null, error },
      hidden: { data: null, error },
    }
  );
}

/** The open customer invoices (InvoicePicker: `invoice_date` desc, 200; MatchAllocationDialog: `due_date` asc). */
export function fetchOpenInvoices<T>(opts: {
  order: "invoice_date" | "due_date";
  limit?: number;
}): Promise<PageRead<T[]>> {
  const q = new URLSearchParams({ order: opts.order });
  if (opts.limit) q.set("limit", String(opts.limit));
  return dataRead<T[]>(`/transactions/open-invoices?${q.toString()}`);
}

/** Which of `ids` already carry a payment voucher (invoice_payments). */
export function fetchPaidInvoiceIds(
  ids: string[],
): Promise<PageRead<{ invoice_id: string }[]>> {
  return dataRead("/transactions/paid-invoice-ids", { ids });
}

/** The open supplier invoices (SupplierInvoicePicker; MatchAllocationDialog with `registered` too). */
export function fetchOpenSupplierInvoices<T>(opts: {
  order: "invoice_date" | "due_date";
  limit?: number;
  withRegistered?: boolean;
}): Promise<PageRead<T[]>> {
  const q = new URLSearchParams({ order: opts.order });
  if (opts.limit) q.set("limit", String(opts.limit));
  if (opts.withRegistered) q.set("with_registered", "1");
  return dataRead<T[]>(`/transactions/open-supplier-invoices?${q.toString()}`);
}

/** Which of `ids` already carry a payment voucher (supplier_invoice_payments). */
export function fetchPaidSupplierInvoiceIds(
  ids: string[],
): Promise<PageRead<{ supplier_invoice_id: string }[]>> {
  return dataRead("/transactions/paid-supplier-invoice-ids", { ids });
}

/**
 * BankTransactionPicker's outgoing rows with no journal entry, supplier invoice or invoice link: date desc, 200
 * (banking.web.03).
 */
export function fetchUnmatchedOutgoingTransactions<T>(): Promise<
  PageRead<T[]>
> {
  return dataRead<T[]>("/transactions/unmatched-outgoing");
}

/** InvoicePicker's open ROT/RUT begäran, newest first. */
export function fetchOpenRotRutPayoutRequests<T>(): Promise<PageRead<T[]>> {
  return dataRead<T[]>("/transactions/open-rot-rut-payout-requests");
}
