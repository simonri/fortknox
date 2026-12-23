// Port of Accounted's src/lib/transactions/is-booked.ts (banking.api.09), the browser half: the pure readers. the gates (assertTransactionBookable, decideBankRowRebooking) are server-only.
/**
 * Reading a bank row's anchors. Whether a live verifikat books the row is the
 * database's answer, one view for every door: public.bank_row_anchors, read
 * through public.open_bank_rows, the is_booked column and
 * public.is_transaction_booked. The anchors are
 *
 *  1. transactions.journal_entry_id: the 1:1 case (categorisation, a match),
 *     at a posted verifikat, or at one a posted correction replaced.
 *
 *  2. transaction_voucher_links, role 'bank_line': the N-tx-to-1-JE case
 *     (bulk-book) and the 1:N split, pointer NULL.
 *
 *  3. invoice_payments / supplier_invoice_payments: the multi-allocation case.
 *     match_batch_allocate writes the pointer too since 20260824120000, so
 *     only older rows are anchored here alone.
 *
 * What follows reads the same anchors when a door needs to know which
 * verifikat it is: the gates, and the labels a list shows.
 */
import { formatVoucher } from "@/lib/bookkeeping/voucher-series-resolver";


interface TxLike {
  id: string;
  journal_entry_id: string | null;
}

/**
 * Resolve the "primary" journal_entry_id to link to from the UI when a
 * tx has multiple anchoring rows. Order of precedence:
 *
 *   1. tx.journal_entry_id (the 1:1 case, always the right answer)
 *   2. First voucher-link row (multi-tx bulk-book points all txs at one JE)
 *   3. First payment row (multi-allocation puts each invoice on its own
 *      payment row but they all share the combined verifikat)
 *
 * Returns null if none of the three are present, in which case the tx
 * is not booked at all.
 */
export function getPrimaryJournalEntryId(
  tx: TxLike,
  payments: {
    transaction_id: string | null;
    journal_entry_id: string | null;
  }[] = [],
  voucherLinks: { transaction_id: string; journal_entry_id: string }[] = [],
): string | null {
  if (tx.journal_entry_id != null) return tx.journal_entry_id;
  const link = voucherLinks.find((v) => v.transaction_id === tx.id);
  if (link) return link.journal_entry_id;
  const payment = payments.find(
    (p) => p.transaction_id === tx.id && p.journal_entry_id != null,
  );
  return payment?.journal_entry_id ?? null;
}

/**
 * The re-booking guards' narrower question: does an embedded
 * transaction_voucher_links set hold a 'bank_line' row? A bank_line row is a
 * slice of the row's bank amount (the bulk-book samlingsverifikat, the 1:N
 * split of issue #1553), so its presence means the row is booked and a
 * second booking (manualLink, categorize, link-journal-entry) must refuse.
 * Rows with role 'other' (a residual booking, lib/reconciliation/residual.ts)
 * or 'clearing' are supplementary anchors. Since #2061 the engine drops them
 * together with the pointer when the main verifikat is reversed, so a row
 * with only a supplementary anchor is a leftover from before that change;
 * such a row must still not be stranded with no way to re-book it, and
 * public.bank_row_anchors reads it as open too.
 */
export function hasBankLineJunctionRow(
  rows: Array<{ role?: string | null }> | null | undefined,
): boolean {
  if (!Array.isArray(rows)) return false;
  return rows.some((row) => (row.role ?? "bank_line") === "bank_line");
}

/**
 * A transaction_voucher_links row as PostgREST embeds it on a transactions
 * select (`transaction_voucher_links(journal_entry_id, role, ...)`): no
 * transaction_id, because the parent row is the transaction. The optional
 * `journal_entry` is the nested voucher label when the reader asked for it.
 */
export interface EmbeddedVoucherLink {
  journal_entry_id: string;
  role?: string | null;
  journal_entry?: {
    voucher_series: string | null;
    voucher_number: number | null;
  } | null;
}

interface TxWithEmbeddedLinks {
  journal_entry_id: string | null;
  transaction_voucher_links?: EmbeddedVoucherLink[] | null;
}

/**
 * Every verifikat a row is anchored to, for a row read WITH the junction
 * embedded: the 1:1 pointer first, then each bank_line junction row (a row
 * split over several verifikat, #1553, or bulk-booked into a
 * samlingsverifikat), deduplicated. Empty means unbooked. Readers that only
 * check `journal_entry_id` show a split row as "Ej bokförd" (crm#48).
 *
 * Supplementary roles ('other', 'clearing') do not count here: they are
 * residual anchors, not the booking of the bank line itself (see
 * hasBankLineJunctionRow).
 */
export function getLinkedJournalEntryIds(tx: TxWithEmbeddedLinks): string[] {
  const out: string[] = [];
  if (tx.journal_entry_id != null) out.push(tx.journal_entry_id);
  for (const link of tx.transaction_voucher_links ?? []) {
    if ((link.role ?? "bank_line") !== "bank_line") continue;
    if (!out.includes(link.journal_entry_id)) out.push(link.journal_entry_id);
  }
  return out;
}

/** Display label for an embedded link's verifikat ("V200"), null when the
 *  reader did not embed journal_entry or the voucher is unnumbered. */
export function embeddedVoucherLabel(link: EmbeddedVoucherLink): string | null {
  const je = link.journal_entry;
  if (!je || je.voucher_number == null) return null;
  return formatVoucher(je);
}

/**
 * A list row as the page shows it: a pointer that books nothing is no pointer,
 * so the row offers Bokför. `is_booked` comes with a list read that names it.
 */
export function withLivePointer<
  T extends { journal_entry_id: string | null; is_booked?: boolean | null },
>(row: T): T {
  return row.is_booked === false && row.journal_entry_id
    ? { ...row, journal_entry_id: null }
    : row;
}
