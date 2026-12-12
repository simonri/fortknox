/**
 * Fetchers behind the reference-data hooks. Pure async functions so they can
 * be unit-tested without React and reused by warm-ups.
 *
 * Fortknox: one transport. Accounted read fiscal periods and cash accounts
 * straight from the browser Supabase client (mirroring the period.list and
 * listForCompany orderings) and fetched the rest from `/api/...`. There is no
 * browser database client here, so every list goes through its API route
 * (`apiFetch`, Accounted's path without `/api`): GET /bookkeeping/fiscal-periods
 * is period.list itself (company filter, newest period first) and GET
 * /cash-accounts is listForCompany (primary first, then ledger account). The
 * routes that do real work the client must not reimplement stay as they were:
 * accounts (the paged chart read), dimensions (ensure_company_dimensions +
 * pagination), booking templates (team scoping + last-used ordering),
 * customers (personal-number masking), suppliers and articles.
 */

import type { DimensionDto } from "@/components/dimensions/types";
import type { CashAccountWithBank } from "@/lib/cash-accounts/labels";
import { apiFetch } from "@/lib/extensions/api-fetch";
import type {
  Article,
  BASAccount,
  BookingTemplateLibrary,
  Customer,
  EmployeeMasked,
  FiscalPeriod,
  Supplier,
} from "@/types";

export class ReferenceFetchError extends Error {
  readonly status: number;
  readonly body: unknown;

  constructor(url: string, status: number, body: unknown) {
    super(`Reference data request failed: ${status} ${url}`);
    this.name = "ReferenceFetchError";
    this.status = status;
    this.body = body;
  }
}

/**
 * A booking_templates row as the list route returns it, with its last-used
 * stamp and the per-company hidden flag. `is_hidden` templates stay in the
 * payload so the settings panel can offer restore; pickers filter them out.
 */
export type BookingTemplateWithUsage = BookingTemplateLibrary & {
  last_used_at: string | null;
  is_hidden: boolean;
};

async function getJson<T>(
  url: string,
  pick: (body: Record<string, unknown>) => unknown,
): Promise<T> {
  const res = await apiFetch(url);
  let body: unknown = null;
  try {
    body = await res.json();
  } catch {
    body = null;
  }
  if (!res.ok) throw new ReferenceFetchError(url, res.status, body);
  const picked = pick((body ?? {}) as Record<string, unknown>);
  return (picked ?? []) as T;
}

/** The company's fiscal periods, newest first (period.list). */
export function fetchFiscalPeriods(
  _companyId: string,
): Promise<FiscalPeriod[]> {
  // The API resolves the active company itself; the id stays in the signature (and the cache key) as in Accounted.
  return getJson<FiscalPeriod[]>("/bookkeeping/fiscal-periods", (b) => b.data);
}

// Each row carries its connection's bank name (the Konto cell and brand marks
// read it through cash-accounts/labels.ts). A row the route serves without the
// embed reads as having no connection. Banking's port of GET /cash-accounts
// embeds bank_connection {bank_name, status} (stubs row
// `route:GET /api/cash-accounts bank_connection embed`).
export async function fetchCashAccounts(
  _companyId: string,
): Promise<CashAccountWithBank[]> {
  const rows = await getJson<
    Array<
      Omit<CashAccountWithBank, "bank_connection"> & {
        bank_connection?: CashAccountWithBank["bank_connection"];
      }
    >
  >("/cash-accounts", (b) => b.data);
  return rows.map((row) => ({
    ...row,
    bank_connection: row.bank_connection ?? null,
  }));
}

export function fetchAccounts(activeOnly = true): Promise<BASAccount[]> {
  const url = activeOnly
    ? "/bookkeeping/accounts"
    : "/bookkeeping/accounts?active=false";
  return getJson<BASAccount[]>(url, (b) => b.data);
}

/**
 * The active subset of a full chart (fetchAccounts(false)), in the same
 * account-number order the route returns. useAccounts keeps one cache entry
 * for the full chart and derives the active list from it.
 */
export function selectAccounts(
  accounts: BASAccount[],
  activeOnly: boolean,
): BASAccount[] {
  return activeOnly
    ? accounts.filter((account) => account.is_active)
    : accounts;
}

export function fetchDimensions(): Promise<DimensionDto[]> {
  return getJson<DimensionDto[]>("/dimensions", (b) => b.dimensions);
}

export function fetchBookingTemplates(): Promise<BookingTemplateWithUsage[]> {
  return getJson<BookingTemplateWithUsage[]>(
    "/settings/booking-templates",
    (b) => b.data,
  );
}

export function fetchCustomers(): Promise<Customer[]> {
  return getJson<Customer[]>("/customers", (b) => b.data);
}

/** One customer by id, archived ones included (GET /customers/{id}); null when the body has none. */
export async function fetchCustomer(
  customerId: string,
): Promise<Customer | null> {
  const row = await getJson<unknown>(
    `/customers/${encodeURIComponent(customerId)}`,
    (b) => b.data,
  );
  return row && typeof row === "object" && !Array.isArray(row)
    ? (row as Customer)
    : null;
}

export function fetchSuppliers(): Promise<Supplier[]> {
  return getJson<Supplier[]>("/suppliers", (b) => b.data);
}

/** The salary roster (GET /salary/employees: personnummer masked); active employees unless includeInactive. */
export function fetchEmployees(
  includeInactive = false,
): Promise<EmployeeMasked[]> {
  const url = includeInactive
    ? "/salary/employees?active=false"
    : "/salary/employees";
  return getJson<EmployeeMasked[]>(url, (b) => b.data);
}

export function fetchArticles(includeInactive = false): Promise<Article[]> {
  const url = includeInactive ? "/articles?include_inactive=1" : "/articles";
  return getJson<Article[]>(url, (b) => b.data);
}
