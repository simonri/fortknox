/**
 * Oracle for banking.api.02's early port of src/lib/transactions/bulk-book.ts: the samlingsverifikat lines
 * bulkBookTransactions builds and its dry-run preview, past the reads. The statements are bulkBookTransactions' own,
 * copied verbatim from the manual_lines branch, the template branch (sum_per_account and one_line_per_tx) and the
 * dry-run return, with applyTemplate, roundOre and mergeDimensionBags imported from Accounted. The DB reads become
 * arguments: `txs` is the selected rows in the order the read returned them, `templateLines` the template's lines
 * (the visibility and is_active checks already passed). enforceBulkBookDimensionPolicy needs the database and is not
 * run: the lines are recorded as they enter it (no account dimension rules), which is also what the preview answers
 * when the company has none. Returns the RPC's p_new_entry as built (raw, so undefined and -0 are kept) and the
 * preview as its wire JSON (JSON.parse(JSON.stringify(preview))), as the client reads it.
 * (parseFloat is spelled Number.parseFloat for the linter: the same function.)
 * Recorded by docs/port/tools/parity/record_banking_bulk_book.py.
 */

import { mergeDimensionBags } from "@/lib/bookkeeping/dimension-resolver";
import { applyTemplate } from "@/lib/bookkeeping/template-library";
import { roundOre } from "@/lib/money";
import type { BulkBookInput } from "@/lib/transactions/bulk-book";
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

type SelectedTx = { id: string; amount: number; description: string | null };

const wire = (body: unknown): unknown => JSON.parse(JSON.stringify(body));

export function bulkBook(
  body: BulkBookInput,
  txs: SelectedTx[],
  templateLines: BookingTemplateLibraryLine[] | null,
): unknown {
  const txTyped = txs;
  const currency = "SEK";
  let newEntryPayload: { description: string; lines: ComputedLine[] } | null =
    null;

  if (body.manual_lines && body.entry_description) {
    newEntryPayload = {
      description: body.entry_description,
      lines: body.manual_lines.map((l, i) => ({
        account_number: l.account_number,
        debit_amount: roundOre(l.debit_amount),
        credit_amount: roundOre(l.credit_amount),
        currency: l.currency,
        line_description: l.line_description,
        sort_order: i,
        // Dimensions PR7: per-line bag wins over the header default.
        dimensions: mergeDimensionBags(body.default_dimensions, l.dimensions),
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

    if (body.mode === "sum_per_account") {
      for (const formLine of applyTemplate(templateLines_, totalAbs)) {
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
          dimensions: body.default_dimensions,
        });
      }
    } else {
      for (const tx of txTyped) {
        for (const formLine of applyTemplate(
          templateLines_,
          Math.abs(tx.amount),
        )) {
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
            dimensions: body.default_dimensions,
          });
        }
      }
    }
    newEntryPayload = { description: body.entry_description, lines };
  }

  const txSum = roundOre(txTyped.reduce((s, t) => s + t.amount, 0));
  const preview = {
    mode: body.existing_journal_entry_id ? "link_existing" : "create_new",
    tx_count: txTyped.length,
    tx_sum: txSum,
    tx_sum_abs: Math.abs(txSum),
    currency,
    ...(body.existing_journal_entry_id
      ? { existing_journal_entry_id: body.existing_journal_entry_id }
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
