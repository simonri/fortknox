// Port of Accounted's src/components/transactions/potential-matches.ts (banking.web.11; ported early by banking.delta.01).
// Fortknox: the reads are GET /transactions/registered-expense-claims (the claims that wait for a payout) and one
// POST /transactions/potential-matches (lib/transactions/page-reads), scoped to the active company by the API.
/**
 * The match suggestions an open bank row carries, as Bankrader shows them:
 * the invoice, supplier invoice, verifikat or ROT/RUT begäran the matcher
 * pointed the row at (revalidated here, since a pointer is never revisited
 * once written), and the person whose utlägg an outflow repays. Read by
 * Bankrader and by Att bokföra, so both lists name the same suggestion.
 */

import {
  groupExpenseClaimsByPerson,
  matchTransactionsToExpensePayouts,
} from "@/lib/expenses/expense-payout-candidates";
import { matchTransactionsToRotRutPayoutSets } from "@/lib/invoices/rot-rut-payout-set-matching";
import {
  fetchPotentialMatchReads,
  fetchRegisteredExpenseClaims,
} from "@/lib/transactions/page-reads";
import type { ExpensePayoutDue } from "@/lib/worklist/types";
import type {
  Customer,
  DeductionType,
  Invoice,
  Supplier,
  SupplierInvoice,
} from "@/types";
import type {
  PotentialRotRutPayout,
  PotentialRotRutPayoutRequest,
  PotentialVoucher,
  TransactionWithInvoice,
} from "./transaction-types";

export type InvoiceWithCustomer = Invoice & { customer?: Customer };
export type SupplierInvoiceWithSupplier = SupplierInvoice & {
  supplier?: Supplier;
};

/**
 * The dialog a row's suggested match is confirmed in: the invoice match
 * (customer or supplier), the ROT/RUT payout's own, the utlägg repayment's
 * own, or none when the row carries no suggestion. An invoice wins when
 * several are present, as on the row's button.
 */
export function suggestedMatchDialog(
  tx: Pick<
    TransactionWithInvoice,
    | "potential_invoice"
    | "potential_supplier_invoice"
    | "potential_rot_rut_payout"
    | "potential_expense_payout"
  >,
): "invoice" | "rot_rut" | "expense_payout" | null {
  if (tx.potential_invoice || tx.potential_supplier_invoice) return "invoice";
  if (tx.potential_rot_rut_payout) return "rot_rut";
  if (tx.potential_expense_payout) return "expense_payout";
  return null;
}

export function buildInvoiceMap(
  rows: InvoiceWithCustomer[] | null,
): Record<string, InvoiceWithCustomer> {
  if (!rows) return {};
  return rows.reduce<Record<string, InvoiceWithCustomer>>((acc, inv) => {
    acc[inv.id] = inv;
    return acc;
  }, {});
}

export function buildSupplierInvoiceMap(
  rows: SupplierInvoiceWithSupplier[] | null,
): Record<string, SupplierInvoiceWithSupplier> {
  if (!rows) return {};
  return rows.reduce<Record<string, SupplierInvoiceWithSupplier>>(
    (acc, inv) => {
      acc[inv.id] = inv;
      return acc;
    },
    {},
  );
}

// Pair unbooked outflows with the person whose utlägg they repay in full
// (lib/expenses/expense-payout-candidates). Read-time: the claims that wait
// for a payout are the candidate pool (a claim on a salary run is not one),
// so this is one small query and nothing for the companies without any.
// Non-fatal like fetchPotentialMatches.
export async function fetchExpensePayoutMatches(
  companyId: string | null,
  rows: {
    id: string;
    amount: number;
    currency: string | null;
    is_business: boolean | null;
    journal_entry_id: string | null;
  }[],
): Promise<{
  byTransaction: Map<string, ExpensePayoutDue>;
  people: ExpensePayoutDue[];
}> {
  const out = new Map<string, ExpensePayoutDue>();
  if (!companyId || rows.length === 0)
    return { byTransaction: out, people: [] };
  let claimRows: Parameters<typeof groupExpenseClaimsByPerson>[0];
  try {
    claimRows =
      await fetchRegisteredExpenseClaims<
        Parameters<typeof groupExpenseClaimsByPerson>[0][number]
      >();
  } catch (error) {
    console.error(
      "[fetchExpensePayoutMatches] expense_claims query failed",
      error,
    );
    return { byTransaction: out, people: [] };
  }
  const people = groupExpenseClaimsByPerson(claimRows);
  for (const [txId, m] of matchTransactionsToExpensePayouts(rows, people))
    out.set(txId, m.person);
  return { byTransaction: out, people };
}

// Fetch the potential invoice/supplier-invoice matches referenced by a page
// of transactions in one parallel round trip. A single-query PostgREST embed
// on potential_supplier_invoice_id is blocked until that FK exists in the
// prod schema cache (see DECISIONS.md archive 2026-07-06).
export async function fetchPotentialMatches(
  companyId: string | null,
  rows: {
    id: string;
    amount: number;
    currency: string | null;
    description?: string | null;
    merchant_name?: string | null;
    is_business: boolean | null;
    journal_entry_id: string | null;
    potential_invoice_id: string | null;
    potential_supplier_invoice_id: string | null;
    potential_rot_rut_payout_request_id?: string | null;
    potential_journal_entry_id?: string | null;
  }[],
) {
  const potentialInvoiceIds = Array.from(
    new Set(
      rows.flatMap((t) =>
        t.potential_invoice_id ? [t.potential_invoice_id] : [],
      ),
    ),
  );
  const potentialSupplierInvoiceIds = Array.from(
    new Set(
      rows.flatMap((t) =>
        t.potential_supplier_invoice_id
          ? [t.potential_supplier_invoice_id]
          : [],
      ),
    ),
  );
  const potentialJournalEntryIds = Array.from(
    new Set(
      rows.flatMap((t) =>
        t.potential_journal_entry_id ? [t.potential_journal_entry_id] : [],
      ),
    ),
  );

  // Fortknox: the four reads are one POST /transactions/potential-matches (lib/transactions/page-reads); the id
  // lists travel in the body, so the TS's 150-id .in() chunks are not needed. Each read keeps its own error.
  // The hint columns are never revisited once written, so an invoice settled
  // by a different transaction leaves a stale pointer behind. Revalidate here:
  // an unmatchable candidate must not reach the row or the match dialog, which
  // would otherwise compare the transaction against a 0 kr remaining balance
  // and call it a partial payment. Journal-entry match suggestions (the
  // sweep's 0.75-0.89 band) are revalidated to posted entries. Open ROT/RUT
  // begäran (Skatteverkets utbetalning): the company's whole open pool, not
  // the hinted ids, serving both the persisted 1:1 hint and the read-time
  // covering set (#2239).
  const reads = await fetchPotentialMatchReads<
    InvoiceWithCustomer,
    SupplierInvoiceWithSupplier,
    unknown,
    unknown
  >({
    invoiceIds: potentialInvoiceIds,
    supplierInvoiceIds: potentialSupplierInvoiceIds,
    journalEntryIds: potentialJournalEntryIds,
    rotRut: !!companyId,
  });
  const invoiceResults = [reads.invoices];
  const supplierInvoiceResults = [reads.supplier_invoices];
  const voucherResults = [reads.journal_entries];
  const rotRutResult = reads.rot_rut_payout_requests;

  // Non-fatal: the transaction list still renders without match hints, but
  // log so a DB failure isn't mistaken for "no potential match".
  for (const r of invoiceResults) {
    if (r.error)
      console.error("[fetchPotentialMatches] invoices query failed", r.error);
  }
  for (const r of supplierInvoiceResults) {
    if (r.error)
      console.error(
        "[fetchPotentialMatches] supplier_invoices query failed",
        r.error,
      );
  }
  for (const r of voucherResults) {
    if (r.error)
      console.error(
        "[fetchPotentialMatches] journal_entries query failed",
        r.error,
      );
  }
  if (rotRutResult.error) {
    console.error(
      "[fetchPotentialMatches] rot_rut_payout_requests query failed",
      rotRutResult.error,
    );
  }

  const rotRutRequests: PotentialRotRutPayoutRequest[] = (
    (rotRutResult.data ?? []) as Array<{
      id: string;
      name: string;
      deduction_type: DeductionType;
      status: string;
      requested_total: number | string;
      decided_total: number | string | null;
      settlement_journal_entry_id: string | null;
      items?: Array<{
        requested_amount: number | string;
        invoice?:
          | { invoice_number: string | null }
          | { invoice_number: string | null }[]
          | null;
      }> | null;
    }>
  ).map((req) => ({
    id: req.id,
    name: req.name,
    deduction_type: req.deduction_type,
    status: req.status,
    requested_total: req.requested_total,
    decided_total: req.decided_total,
    settlement_journal_entry_id: req.settlement_journal_entry_id,
    invoices: (req.items ?? []).map((item) => {
      const inv = Array.isArray(item.invoice) ? item.invoice[0] : item.invoice;
      return {
        invoice_number: inv?.invoice_number ?? null,
        requested_amount: item.requested_amount,
      };
    }),
  }));
  const rotRutById = new Map(
    rotRutRequests.map((req) => [req.id, req] as const),
  );
  // Per row: the persisted 1:1 hint when its begäran is still open, else the
  // exact covering set over the open pool (several begäran in one transfer).
  const rotRutByTransaction = new Map<string, PotentialRotRutPayout>();
  for (const row of rows) {
    const hinted = row.potential_rot_rut_payout_request_id
      ? rotRutById.get(row.potential_rot_rut_payout_request_id)
      : undefined;
    if (hinted) rotRutByTransaction.set(row.id, { requests: [hinted] });
  }
  for (const [txId, match] of matchTransactionsToRotRutPayoutSets(
    rows,
    rotRutRequests,
  )) {
    rotRutByTransaction.set(txId, { requests: match.requests });
  }

  const voucherMap: Record<string, PotentialVoucher> = {};
  for (const je of voucherResults.flatMap(
    (r) =>
      (r.data ?? []) as Array<{
        id: string;
        voucher_series: string;
        voucher_number: number;
        entry_date: string;
        description: string | null;
      }>,
  )) {
    voucherMap[je.id] = {
      journal_entry_id: je.id,
      voucher_series: je.voucher_series,
      voucher_number: je.voucher_number,
      entry_date: je.entry_date,
      description: je.description,
    };
  }

  return {
    invoiceMap: buildInvoiceMap(invoiceResults.flatMap((r) => r.data ?? [])),
    supplierInvoiceMap: buildSupplierInvoiceMap(
      supplierInvoiceResults.flatMap((r) => r.data ?? []),
    ),
    voucherMap,
    rotRutByTransaction,
  };
}
