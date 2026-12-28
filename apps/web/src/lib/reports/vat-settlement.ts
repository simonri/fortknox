/**
 * Web copy of Accounted's src/lib/reports/vat-settlement.ts (reports.api.09), in part, with the TS bodies: the proposal's
 * shapes and what its existing entries say. The proposal itself is built by api/reports/vat_settlement.py.
 */
import type { VatPeriodType } from "@/types";

export interface VatSettlementProposalLine {
  account_number: string;
  debit_amount: number;
  credit_amount: number;
  line_description?: string;
}

/**
 * A settlement entry already booked (or drafted) for the period: inside it,
 * tagged (source_type 'vat_settlement') or detected by shape (a manual
 * momsomföring clearing 26xx to 2650/1650 or straight to the skattekonto, see
 * fetchVatAccountTotals in vat-declaration.ts), unless its amounts make it
 * the previous period's or the settlement of a balance carried in from before
 * the period (carriedBalanceSettlements); or dated after it, tagged with this
 * period's text or tied to it by amount (late_settlement).
 */
export interface VatSettlementExistingEntry {
  id: string;
  status: string;
  entry_date: string;
  source_type: string | null;
  voucher_series: string | null;
  voucher_number: number | null;
  /**
   * Set on a posted momsredovisning dated after the period that settles it by
   * amount: it clears exactly the period's VAT balances (`cleared`) and moves
   * the filed net (`net`) to 2650/1650 or straight to the skattekonto (`via`).
   */
  late_settlement?: {
    cleared: number;
    net: number;
    via: "net_account" | "tax_account";
  };
}

/**
 * Why the proposed entry date is not the period's last day: the fiscal year
 * holding it is closed (bokslut done) or locked, or the company lock date
 * covers it. The DB triggers refuse a verifikat there, so the proposal moves
 * to the first date after it that is open.
 */
export type VatSettlementDateReason =
  | "period_closed"
  | "period_locked"
  | "company_lock_date";

export interface VatSettlementProposal {
  period: {
    type: VatPeriodType;
    year: number;
    period: number;
    start: string;
    end: string;
  };
  /** Swedish period label, e.g. "Kvartal 1 2026" (Skatteverket-bound wording). */
  period_label: string;
  /**
   * Proposed entry date: the period's last day when the books accept it,
   * otherwise the first open date after it (entry_date_reason says why).
   */
  entry_date: string;
  /** Null when entry_date is the period's last day. */
  entry_date_reason: VatSettlementDateReason | null;
  /** Proposed verifikationstext, e.g. "Momsredovisning Kvartal 1 2026". */
  description: string;
  /**
   * The verifikat that settles the period. With partly_settled it is only
   * what the period's posted momsredovisningar left on the accounts.
   */
  lines: VatSettlementProposalLine[];
  /** Ruta 49 as filed (whole kronor, signed: positive = att betala). */
  filed_net: number;
  /** Signed öre gap balanced on 3740 (positive = credited, negative = debited). */
  rounding_amount: number;
  /**
   * True when `lines` is empty: the period has no VAT activity to clear, and
   * its posted momsredovisningar left nothing on the accounts either.
   */
  is_empty: boolean;
  /**
   * True when the momsredovisningar already posted for the period (the
   * posted ones in existing_entries) cleared only part of its VAT
   * (crm#1855), or cleared an account past the balance a later verifikat of
   * the period left on it (#3624): `lines` then clears what is left, never
   * again what they moved. They still gate booking (#984).
   */
  partly_settled: boolean;
  existing_entries: VatSettlementExistingEntry[];
}

/**
 * Posted settlement that gates re-booking, the latest one: tagged
 * `vat_settlement` and shape-detected momsomföring both land in
 * `existing_entries`, newest first. The refusal names it as
 * details.journal_entry_id; the UI names every one (postedVatSettlements).
 */
export function findPostedVatSettlement(
  entries: VatSettlementExistingEntry[] | undefined,
): VatSettlementExistingEntry | undefined {
  return postedVatSettlements(entries)[0];
}

/**
 * Every posted settlement in `existing_entries`, in its order. Each one gates
 * re-booking on its own, so advice to reverse and book the period again names
 * all of them (#3646): reversing only the first leaves the period booked.
 */
export function postedVatSettlements(
  entries: VatSettlementExistingEntry[] | undefined,
): VatSettlementExistingEntry[] {
  return entries?.filter((e) => e.status === "posted") ?? [];
}

/** Draft settlement, ignored when a posted one already exists. */
export function findDraftVatSettlement(
  entries: VatSettlementExistingEntry[] | undefined,
): VatSettlementExistingEntry | undefined {
  if (findPostedVatSettlement(entries)) return undefined;
  return entries?.find((e) => e.status === "draft");
}

export function vatSettlementBookingStatus(
  entries: VatSettlementExistingEntry[] | undefined,
): "booked" | "draft" | "none" {
  if (findPostedVatSettlement(entries)) return "booked";
  if (findDraftVatSettlement(entries)) return "draft";
  return "none";
}
