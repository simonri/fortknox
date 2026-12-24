/**
 * Oracle for invoicing.api.14 (record_invoicing_api14.py): the kundorder quantity and line math and the customer
 * voucher scorer, all computed in doubles by the TS.
 *
 * - normalizeLines: src/lib/sales-orders/lines.ts#normalizeSalesOrderLines.
 * - roundQty / qtyGreater / progress / withInvoiced: src/lib/sales-orders/progress.ts (withInvoicedQuantities takes
 *   the invoiced Map as the fixture's `$map`).
 * - pickLines / deliveryDate: src/lib/sales-orders/create-invoice-from-order.ts, each picked line reduced to
 *   {id, quantity} so the fixture does not repeat the order.
 * - amountBand / dateWithinDays: src/lib/invoices/voucher-matching-shared.ts.
 * - voucherMatches: src/lib/invoices/voucher-matching.ts#findMatchingVouchersForInvoice over a fake client that
 *   ignores every filter and answers each read with the case's seeded rows: the invoice_settlement_side rpc (the side
 *   by the case's method), journal_entries and journal_entry_lines (the vouchers with their settlement lines, as the
 *   server would have filtered them; the sale guard's read gets every line), invoice_payments (the rows on the
 *   vouchers), invoice_items (none) and fiscal_periods (the rows, or an error when `periods` is null).
 */

import { invoiceSettlementSideFor } from "@/lib/invoices/invoice-settlement-side";
import { findMatchingVouchersForInvoice } from "@/lib/invoices/voucher-matching";
import {
  candidateAmountBand,
  isDateWithinDays,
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

export function dateWithinDays(a: string, b: string, days: number) {
  return isDateWithinDays(a, b, days);
}

type Answer = { data: unknown; error: unknown };

function fakeChain(answer: (columns: string) => Answer) {
  let columns = "";
  const chain: Record<string, unknown> = {};
  for (const method of [
    "eq",
    "in",
    "gte",
    "lte",
    "gt",
    "like",
    "or",
    "order",
    "range",
    "limit",
  ]) {
    chain[method] = () => chain;
  }
  chain.select = (selected: string) => {
    columns = selected;
    return chain;
  };
  chain.maybeSingle = () => Promise.resolve(answer(columns));
  // biome-ignore lint/suspicious/noThenProperty: PostgREST builders are thenables; the double has to be one too
  chain.then = (resolve: (val: unknown) => void) => resolve(answer(columns));
  return chain;
}

type Voucher = Row & {
  id: string;
  journal_entry_lines: Row[];
  other_lines: Row[];
};

export async function voucherMatches(setup: {
  invoice: Row;
  accounting_method: string | null;
  entries: Voucher[];
  uses: Row[];
  periods: Row[] | null;
  limit?: number;
  include_shared?: boolean;
  named?: boolean;
}) {
  const linesOf = (entry: Voucher, lines: Row[]) =>
    lines.map((line) => ({ ...line, journal_entry_id: entry.id }));
  const rows = (table: string, columns: string): Answer => {
    switch (table) {
      case "journal_entries":
        return {
          data: setup.entries.map(
            ({ journal_entry_lines: _l, other_lines: _o, ...entry }) => entry,
          ),
          error: null,
        };
      case "journal_entry_lines":
        return {
          data: setup.entries.flatMap((entry) =>
            linesOf(
              entry,
              columns.includes("amount_in_currency")
                ? entry.journal_entry_lines
                : [...entry.journal_entry_lines, ...entry.other_lines],
            ),
          ),
          error: null,
        };
      case "invoice_payments":
        return { data: setup.uses, error: null };
      case "invoice_items":
        return { data: [], error: null };
      case "fiscal_periods":
        return setup.periods === null
          ? { data: null, error: { message: "periods unavailable" } }
          : { data: setup.periods, error: null };
      default:
        throw new Error(`unexpected table ${table}`);
    }
  };
  const side = invoiceSettlementSideFor(setup.accounting_method, null);
  const supabase = {
    from: (table: string) => fakeChain((columns) => rows(table, columns)),
    rpc: () =>
      fakeChain(() => ({
        data: {
          settlement_side: side.side,
          account_prefix: side.accountPrefix,
          entry_side: side.entrySide,
        },
        error: null,
      })),
  };
  return findMatchingVouchersForInvoice(
    supabase as never,
    "company-1",
    setup.invoice as never,
    {
      ...(setup.limit === undefined ? {} : { limit: setup.limit }),
      includeShared: setup.include_shared === true,
      ...(setup.named ? { voucher: { series: null, number: 1 } } : {}),
    },
  );
}
