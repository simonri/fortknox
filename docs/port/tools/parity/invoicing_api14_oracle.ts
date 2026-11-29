/**
 * Oracle for invoicing.api.14 (record_invoicing_api14.py): the kundorder quantity and line math and the customer
 * voucher scorer, all computed in doubles by the TS.
 *
 * - normalizeLines: src/lib/sales-orders/lines.ts#normalizeSalesOrderLines.
 * - roundQty / qtyGreater / progress / withInvoiced: src/lib/sales-orders/progress.ts (withInvoicedQuantities takes
 *   the invoiced Map as the fixture's `$map`).
 * - pickLines / deliveryDate: src/lib/sales-orders/create-invoice-from-order.ts, each picked line reduced to
 *   {id, quantity} so the fixture does not repeat the order.
 * - amountBand / round2 / dateWithinDays: src/lib/invoices/voucher-matching-shared.ts.
 * - voucherMatches: src/lib/invoices/voucher-matching.ts#findMatchingVouchersForInvoice over a fake client that
 *   ignores every filter and answers each read with the case's seeded rows: company_settings (the accounting method,
 *   or no row), journal_entries (the entries with their embedded matched lines, as the server would have filtered
 *   them), invoice_payments (the rows already linked to this invoice) and fiscal_periods (the rows, or an error when
 *   `periods` is null).
 */

import { findMatchingVouchersForInvoice } from "@/lib/invoices/voucher-matching";
import {
  candidateAmountBand,
  isDateWithinDays,
  round2 as sharedRound2,
} from "@/lib/invoices/voucher-matching-shared";
import {
  deliveryDateFor,
  type PickedLine,
  pickLines as pickOrderLines,
} from "@/lib/sales-orders/create-invoice-from-order";
import { normalizeSalesOrderLines } from "@/lib/sales-orders/lines";
import {
  deliveryProgress,
  invoicingProgress,
  qtyGreater,
  roundQty,
  withInvoicedQuantities,
} from "@/lib/sales-orders/progress";

type Row = Record<string, unknown>;

export { qtyGreater, roundQty, withInvoicedQuantities };

// eslint-disable-next-line @typescript-eslint/no-explicit-any
export function normalizeLines(items: any[], customer: any) {
  return normalizeSalesOrderLines(items, customer);
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
export function progress(items: any[]) {
  return {
    delivery: deliveryProgress(items),
    invoicing: invoicingProgress(items),
  };
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
export function pickLines(order: any, input: any) {
  const result = pickOrderLines(order, input);
  if (!result.ok) return result;
  return {
    ok: true,
    picked: result.picked.map((p) => ({ id: p.item.id, quantity: p.quantity })),
    deliveryDate: deliveryDateFor(result.picked),
  };
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
export function deliveryDate(picked: any[]) {
  return deliveryDateFor(picked as PickedLine[]);
}

export function amountBand(remaining: number, total: number) {
  return candidateAmountBand(remaining, total);
}

export function round2(n: number) {
  return sharedRound2(n);
}

export function dateWithinDays(a: string, b: string, days: number) {
  return isDateWithinDays(a, b, days);
}

function fakeChain(answer: () => { data: unknown; error: unknown }) {
  const chain: Record<string, unknown> = {};
  for (const method of [
    "select",
    "eq",
    "in",
    "gte",
    "lte",
    "gt",
    "like",
    "or",
    "limit",
  ]) {
    chain[method] = () => chain;
  }
  chain.maybeSingle = () => Promise.resolve(answer());
  // biome-ignore lint/suspicious/noThenProperty: PostgREST builders are thenables; the double has to be one too
  chain.then = (resolve: (val: unknown) => void) => resolve(answer());
  return chain;
}

export async function voucherMatches(setup: {
  invoice: Row;
  accounting_method: string | null;
  entries: Row[];
  links: string[];
  periods: Row[] | null;
  limit?: number;
}) {
  const supabase = {
    from: (table: string) =>
      fakeChain(() => {
        switch (table) {
          case "company_settings":
            return {
              data:
                setup.accounting_method === null
                  ? null
                  : { accounting_method: setup.accounting_method },
              error: null,
            };
          case "journal_entries":
            return { data: setup.entries, error: null };
          case "invoice_payments":
            return {
              data: setup.links.map((id) => ({ journal_entry_id: id })),
              error: null,
            };
          case "fiscal_periods":
            return setup.periods === null
              ? { data: null, error: { message: "periods unavailable" } }
              : { data: setup.periods, error: null };
          default:
            throw new Error(`unexpected table ${table}`);
        }
      }),
  };
  return findMatchingVouchersForInvoice(
    supabase as never,
    "company-1",
    setup.invoice as never,
    setup.limit === undefined ? {} : { limit: setup.limit },
  );
}
