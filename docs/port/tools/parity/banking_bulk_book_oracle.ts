/**
 * Oracle for banking.api.02's early port of src/lib/transactions/bulk-book.ts: the samlingsverifikat lines
 * bulkBookTransactions builds and its dry-run preview, past the reads. The statements are bulkBookTransactions' own,
 * copied verbatim from the manual_lines branch, the template branch (sum_per_account and one_line_per_tx) and the
 * dry-run return, with applyTemplate, roundOre and mergeDimensionBags imported from Accounted. The DB reads become
 * arguments: `txs` is the selected rows in the order the read returned them, `templateLines` the template's lines
 * (the visibility and is_active checks already passed, the skattekonto account in place), `ledgers` what the rows
 * settle on. enforceBulkBookDimensionPolicy needs the database and is not
 * run: the lines are recorded as they enter it (no account dimension rules), which is also what the preview answers
 * when the company has none. Returns the RPC's p_new_entry as built (raw, so undefined and -0 are kept) and the
 * preview as its wire JSON (JSON.parse(JSON.stringify(preview))), as the client reads it.
 * At the pin the preview's lines also carry the chart's account names (withAccountNames, a read): left out here, and
 * existing_entry_date is the linked verifikat's, an argument.
 * (parseFloat is spelled Number.parseFloat for the linter: the same function.)
 * Recorded by docs/port/tools/parity/record_banking_bulk_book.py.
 */

import { bankNetAccountTest, isCashLedger } from "@/lib/bookkeeping/bank-leg";
import { mergeDimensionBags } from "@/lib/bookkeeping/dimension-resolver";
import { applyTemplate } from "@/lib/bookkeeping/template-library";
import { isGeneratedVatAccount } from "@/lib/bookkeeping/vat-entries";
import { roundOre } from "@/lib/money";
import type {
  BankNetMismatch,
  BulkBookInput,
} from "@/lib/transactions/bulk-book";
import type { BookingTemplateLibraryLine } from "@/types";

interface ComputedLine {
  account_number: string;
  debit_amount: number;
  credit_amount: number;
  currency: string;
  line_description?: string;
  sort_order?: number;
  dimensions?: Record<string, string>;
}

type SelectedTx = {
  id: string;
  date: string;
  amount: number;
  description: string | null;
  merchant_name: string | null;
};

/** manualBusinessLineTest, verbatim. */
function manualBusinessLineTest(
  ledgers: string[],
): (account: string) => boolean {
  const isBankSide = bankNetAccountTest(ledgers);
  return (account) => !isBankSide(account) && !isGeneratedVatAccount(account);
}

const wire = (body: unknown): unknown => JSON.parse(JSON.stringify(body));

export function bulkBook(
  body: BulkBookInput,
  txs: SelectedTx[],
  templateLines: BookingTemplateLibraryLine[] | null,
  existingEntryDate: string | null,
  ledgers: string[],
): unknown {
  const txTyped = txs;
  const currency = "SEK";
  let newEntryPayload: { description: string; lines: ComputedLine[] } | null =
    null;

  if (body.manual_lines && body.entry_description) {
    let isBusinessLine: (account: string) => boolean = () => false;
    if (body.default_dimensions) {
      isBusinessLine = manualBusinessLineTest(ledgers);
    }
    newEntryPayload = {
      description: body.entry_description,
      lines: body.manual_lines.map((l, i) => ({
        account_number: l.account_number,
        debit_amount: roundOre(l.debit_amount),
        credit_amount: roundOre(l.credit_amount),
        currency: l.currency,
        line_description: l.line_description,
        sort_order: i,
        // Dimensions PR7: per-line bag wins over the header default, which
        // tags the business lines only (crm#1313).
        dimensions: mergeDimensionBags(
          isBusinessLine(l.account_number)
            ? body.default_dimensions
            : undefined,
          l.dimensions,
        ),
      })),
    };
  } else if (body.template_id && body.mode && body.entry_description) {
    const tpl = { lines: templateLines };
    const templateLines_ = (tpl.lines ?? []) as BookingTemplateLibraryLine[];
    const totalAbs = roundOre(
      txTyped.reduce((s, t) => s + Math.abs(t.amount), 0),
    );
    const lines: ComputedLine[] = [];
    let sortOrder = 0;
    const applied = (amount: number) =>
      applyTemplate(templateLines_, amount).map((formLine, i) => ({
        formLine,
        dimensions: mergeDimensionBags(
          templateLines_[i]?.type === "business"
            ? body.default_dimensions
            : undefined,
          formLine.dimensions,
        ),
      }));

    if (body.mode === "sum_per_account") {
      for (const { formLine, dimensions } of applied(totalAbs)) {
        const debit = Number.parseFloat(formLine.debit_amount || "0") || 0;
        const credit = Number.parseFloat(formLine.credit_amount || "0") || 0;
        if (debit === 0 && credit === 0) continue;
        lines.push({
          account_number: formLine.account_number,
          debit_amount: roundOre(debit),
          credit_amount: roundOre(credit),
          currency,
          line_description: formLine.line_description || undefined,
          sort_order: sortOrder++,
          dimensions,
        });
      }
    } else {
      for (const tx of txTyped) {
        for (const { formLine, dimensions } of applied(Math.abs(tx.amount))) {
          const debit = Number.parseFloat(formLine.debit_amount || "0") || 0;
          const credit = Number.parseFloat(formLine.credit_amount || "0") || 0;
          if (debit === 0 && credit === 0) continue;
          const txTag = (tx.description || "").slice(0, 40).trim();
          lines.push({
            account_number: formLine.account_number,
            debit_amount: roundOre(debit),
            credit_amount: roundOre(credit),
            currency,
            line_description: txTag
              ? `${formLine.line_description ?? ""}: ${txTag}`.trim()
              : formLine.line_description || undefined,
            sort_order: sortOrder++,
            dimensions,
          });
        }
      }
    }
    newEntryPayload = { description: body.entry_description, lines };
  }

  const txSum = roundOre(txTyped.reduce((s, t) => s + t.amount, 0));
  const first = txTyped.find((t) => t.id === body.tx_ids[0]) ?? txTyped[0]!;
  const dates = Array.from(new Set(txTyped.map((t) => t.date))).sort();
  const preview = {
    mode: body.existing_journal_entry_id ? "link_existing" : "create_new",
    tx_count: txTyped.length,
    tx_date: dates.length > 1 ? dates[0]! : first.date,
    ...(dates.length > 1 ? { tx_date_to: dates[dates.length - 1]! } : {}),
    direction: first.amount > 0 ? "income" : "expense",
    lead_description: String(first.merchant_name || first.description || "")
      .trim()
      .slice(0, 40),
    tx_sum: txSum,
    tx_sum_abs: Math.abs(txSum),
    currency,
    ...(body.existing_journal_entry_id
      ? {
          existing_journal_entry_id: body.existing_journal_entry_id,
          existing_entry_date: existingEntryDate,
        }
      : {}),
    ...(newEntryPayload
      ? {
          entry_description: newEntryPayload.description,
          lines: newEntryPayload.lines,
        }
      : {}),
    ...(body.force ? { duplicate_guard: "bypassed (force=true)" } : {}),
    note: "The RPC re-checks date, direction, balance, period locks and not-already-booked at commit.",
  };
  return { payload: newEntryPayload, preview: wire(preview) };
}

/** bankNetMismatch, verbatim: its module imports server-only, which the recorder cannot load. */
export function bankNetMismatch(
  rows: ReadonlyArray<{ ledger: string; amount: number }>,
  lines: ReadonlyArray<{
    account_number: string;
    debit_amount: number | string;
    credit_amount: number | string;
  }>,
): BankNetMismatch | null {
  const net = (test: (account: string) => boolean) =>
    roundOre(
      lines
        .filter((l) => test(String(l.account_number)))
        .reduce(
          (s, l) => s + Number(l.debit_amount) - Number(l.credit_amount),
          0,
        ),
    );
  const txSum = roundOre(rows.reduce((s, r) => s + r.amount, 0));
  const linesBankNet = net(bankNetAccountTest(rows.map((r) => r.ledger)));
  const base = { tx_sum: txSum, lines_bank_net: linesBankNet };
  const ledgers = Array.from(new Set(rows.map((r) => r.ledger))).sort();
  const offLedger = ledgers.flatMap((ledger) => {
    const ledgerSum = roundOre(
      rows.filter((r) => r.ledger === ledger).reduce((s, r) => s + r.amount, 0),
    );
    const ledgerNet = net((account) => account === ledger);
    return Math.abs(ledgerNet - ledgerSum) > 0.005
      ? [{ account: ledger, account_tx_sum: ledgerSum, account_net: ledgerNet }]
      : [];
  });
  if (Math.abs(linesBankNet - txSum) > 0.005) {
    if (offLedger.length > 0) return { ...base, ...offLedger[0]! };
    // Each ledger moves by its own rows: what is left is another of the
    // company's cash accounts, the other end of a transfer.
    const transfer = Array.from(
      new Set(
        lines
          .map((l) => String(l.account_number))
          .filter((a) => isCashLedger(a) && !ledgers.includes(a)),
      ),
    ).sort();
    return transfer.length > 0
      ? { ...base, transfer_accounts: transfer }
      : base;
  }
  return offLedger.length > 0 ? { ...base, ...offLedger[0]! } : null;
}
