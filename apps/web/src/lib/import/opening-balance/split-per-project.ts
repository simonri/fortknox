/**
 * The shapes of Accounted's src/lib/import/opening-balance/split-per-project.ts (import_export.api.08), copied for
 * the browser: SplitOpeningBalanceDialog (bookkeeping, ported early by bookkeeping.web.01) imports only these types.
 * The planning and the service stay server side, where import_export ports them (api.sie, still PortStub). Type-only
 * web copy under EXECUTOR's web-copy rule; import_export's row notes `also web:` it when that module lands.
 */

/** A line of the IB verifikat as it stands. */
export interface CurrentIbLine {
  id: string;
  account_number: string;
  debit_amount: number;
  credit_amount: number;
  line_description: string | null;
  dimensions: Record<string, string>;
  currency: string | null;
}

/** A line as the preview shows it: one side, plus the signed amount. */
export interface SplitLineView {
  debit_amount: number;
  credit_amount: number;
  /** Signed, debit positive. */
  amount: number;
  dimensions: Record<string, string>;
  line_description: string | null;
}

export type SplitAccountStatus = "change" | "unchanged" | "skipped";

/**
 * Why an account that would change is left alone: its IB already carries a
 * project split that differs from the proposal (never overwritten), or the
 * inline rättelse can strike neither a foreign-currency line (its conversion
 * data cannot be reproduced) nor a line with its own underlag link.
 */
export type SplitSkipReason =
  | "existing_split"
  | "foreign_currency"
  | "line_document";

export interface SplitAccountPlan {
  account_number: string;
  account_name: string | null;
  /** The account's current IB, which the split keeps exactly. */
  total: number;
  status: SplitAccountStatus;
  skip_reason: SplitSkipReason | null;
  current_lines: Array<SplitLineView & { journal_entry_line_id: string }>;
  proposed_lines: SplitLineView[];
}

export interface UnresolvedDimension {
  sie_dim_no: string;
  code: string;
  reason: "unknown_dimension" | "resetting_dimension" | "unknown_value";
  accounts: string[];
}

export interface SplitBlocker {
  code: string;
  message_sv: string;
  message_en: string;
  details?: Record<string, unknown>;
}

export interface OpeningBalanceSplitPreview {
  fiscal_period_id: string;
  fiscal_period_name: string | null;
  journal_entry_id: string | null;
  /** The IB verifikat's label, e.g. "A1". */
  voucher: string | null;
  source: "previous_year";
  source_fiscal_period_id: string | null;
  source_fiscal_period_name: string | null;
  /** False while the previous year is still open: its balances may move. */
  source_period_closed: boolean | null;
  /** SIE numbers of the dimensions whose balances carry, e.g. ["6"]. */
  accumulating_dimensions: string[];
  method: "inline_rattelse";
  accounts_to_change: number;
  accounts_unchanged: number;
  accounts_skipped: number;
  /**
   * What the split moves, in SEK: the largest side (debit or credit) of the
   * lines struck or added over the changing accounts. Read by the
   * unattended-commit ceiling, like correct_entry_lines_inline's.
   */
  changed_amount_sek: number;
  /** True when there is something to split and nothing blocks it. */
  can_apply: boolean;
  /** Why the split cannot run now (the code the apply answers), or null. */
  blocked: SplitBlocker | null;
  unresolved_dimensions: UnresolvedDimension[];
  /** Names of the object codes the lines carry, for display. */
  dimension_values: Array<{
    sie_dim_no: string;
    code: string;
    name: string;
    is_active: boolean;
  }>;
  accounts: SplitAccountPlan[];
  /** Identifies this exact split: pin it as expected_fingerprint. */
  fingerprint: string;
}

export interface OpeningBalanceSplitResult {
  fiscal_period_id: string;
  journal_entry_id: string;
  /** False when the IB already matched the split: nothing was written. */
  applied: boolean;
  accounts_changed: string[];
  accounts_skipped: Array<{ account_number: string; reason: SplitSkipReason }>;
  lines_struck: number;
  lines_added: number;
  /** One journal_entry_rattelse_log row per inline rättelse call. */
  rattelse_log_ids: string[];
  fingerprint: string;
}

export interface OpeningBalanceSplitInput {
  fiscal_period_id: string;
  /** The preview's fingerprint: the apply refuses when the split changed since. */
  expected_fingerprint?: string;
}
