/**
 * The invoice and quote list page's browser reads that ran through supabase-js in Accounted (invoicing.web.02, at the pin
 * by invoicing.delta.02), over the Fortknox-only routes of api.invoices.list_reads. The row and deduction reads reject
 * when they failed, as fetchAllRows threw.
 */
import type { CollectionsStage } from "@/lib/collections/connect-contract";
import { apiFetch } from "@/lib/extensions/api-fetch";
import type {
  InvoiceDeductionFacts,
  InvoiceListRow,
} from "@/lib/invoices/invoice-list-row";

const PAGE_SIZE = 1000;
/** fetchAllRows: the first two pages one by one, then three side by side. */
const PAGES_IN_FLIGHT = 3;
const SEQUENTIAL_PAGES = 2;

async function readData<T>(path: string): Promise<T> {
  const res = await apiFetch(path);
  const body = (await res.json().catch(() => null)) as {
    data?: T;
    error?: unknown;
  } | null;
  if (!res.ok || body?.data === undefined) {
    const error = body?.error;
    throw new Error(
      typeof error === "string" ? error : `${path} answered ${res.status}`,
    );
  }
  return body.data;
}

export interface InvoiceListRowsQuery {
  /** Quotes only (/quotes) instead of every kind. */
  quotesOnly: boolean;
  /** One fiscal year's invoice dates, both days included; null reads every year. */
  scope: { from: string; to: string } | null;
  /** Called once with the first page when it is full, before the older rows are read. */
  onFirstPage?: (rows: InvoiceListRow[]) => void;
}

/** Every row of the list, newest first (invoice_date, then id): fetchAllRows over GET /invoices/list-rows. */
export async function fetchInvoiceListRows({
  quotesOnly,
  scope,
  onFirstPage,
}: InvoiceListRowsQuery): Promise<InvoiceListRow[]> {
  const readPage = (offset: number) => {
    const params = new URLSearchParams();
    if (quotesOnly) params.set("kind", "quote");
    if (scope) {
      params.set("from", scope.from);
      params.set("to", scope.to);
    }
    params.set("limit", String(PAGE_SIZE));
    params.set("offset", String(offset));
    return readData<InvoiceListRow[]>(`/invoices/list-rows?${params}`);
  };

  const byId = new Map<string, InvoiceListRow>();
  let pages = 0;
  for (;;) {
    const inFlight = pages < SEQUENTIAL_PAGES ? 1 : PAGES_IN_FLIGHT;
    const offset = pages * PAGE_SIZE;
    const read = await Promise.all(
      Array.from({ length: inFlight }, (_, i) =>
        readPage(offset + i * PAGE_SIZE),
      ),
    );
    for (const page of read) {
      for (const row of page) if (!byId.has(row.id)) byId.set(row.id, row);
      pages += 1;
      if (page.length < PAGE_SIZE) return [...byId.values()];
      if (pages === 1) onFirstPage?.(page);
    }
  }
}

/**
 * The begäran each invoice sits in and the kinds of its deduction lines, by
 * invoice id: what the skattereduktion column reads beyond the row. Two
 * small reads for the company instead of two embeds on every invoice.
 */
export async function fetchDeductionFacts(): Promise<
  Map<string, InvoiceDeductionFacts>
> {
  const { requests, invoices } = await readData<{
    requests: Array<{
      id: string;
      status: string;
      created_at: string;
      items: Array<{ invoice_id: string }> | null;
    }>;
    invoices: Array<{
      id: string;
      deduction_lines: Array<{ deduction_type: string | null }> | null;
    }>;
  }>("/invoices/deduction-facts");
  const facts = new Map<string, InvoiceDeductionFacts>();
  for (const { items, ...request } of requests) {
    for (const item of items ?? []) {
      const entry = facts.get(item.invoice_id) ?? {};
      entry.rot_rut_items = [...(entry.rot_rut_items ?? []), { request }];
      facts.set(item.invoice_id, entry);
    }
  }
  for (const invoice of invoices) {
    facts.set(invoice.id, {
      ...facts.get(invoice.id),
      deduction_lines: invoice.deduction_lines,
    });
  }
  return facts;
}

/** What one fiscal year's rows cannot answer; null for a part that could not be read. */
export function fetchInvoiceRegisterFacts(quotesOnly: boolean): Promise<{
  any_row: boolean | null;
  any_past_due: boolean | null;
}> {
  return readData(`/invoices/register-facts${quotesOnly ? "?kind=quote" : ""}`);
}

/** The collection_open_invoice_ids and collection_attention_case_ids RPCs; null for one that could not be read. */
export function fetchInvoiceCollectionCases(): Promise<{
  open: Array<{
    invoice_id: string;
    stage: CollectionsStage;
    in_collection: boolean;
    display_name: string | null;
  }> | null;
  attention: Array<{ invoice_id: string; reason: string }> | null;
}> {
  return readData("/invoices/collection-cases");
}
