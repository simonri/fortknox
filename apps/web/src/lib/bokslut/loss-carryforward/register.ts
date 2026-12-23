// Types-only stub of Accounted's src/lib/bokslut/loss-carryforward/register.ts for the year-end cards
// (bookkeeping.web.10). Closing owns the file and replaces this copy with its port. Row:
// docs/port/manifest/stubs/bookkeeping.csv.

import type { LossCarryforwardSource, OwnershipChangeSource } from "./schemas";

/** calculator.ts's, beside this file in Accounted. */
export type LossYearWarningCode =
  /** A beloppsspärr applies but the utgift is missing: 4.14 b is not computed and nothing is cut. */
  | "amount_block_missing_cost"
  /** A manual 4.14 b differs from the computed beloppsspärr. */
  | "amount_block_manual_differs"
  /** The koncernbidragsspärr applies but the year's result is missing: 4.14 c is not computed. */
  | "group_block_missing_result"
  /** The koncernbidragsspärr continues but the previous year is not in the register: 4.14 c is not computed. */
  | "group_block_missing_pool"
  /** A manual 4.14 c differs from the computed koncernbidragsspärr. */
  | "group_block_manual_differs";

export interface FiscalPeriodRef {
  id: string;
  name: string;
  period_start: string;
  period_end: string;
}

export type LossCarryforwardWarningCode =
  | LossYearWarningCode
  /** 4.14 a differs from what the previous year in the register carries forward. */
  | "brought_forward_differs"
  /** The stored figures differ from what the register computes today (an earlier year changed): save the year again. */
  | "recompute_differs";

export interface LossCarryforwardWarning {
  code: LossCarryforwardWarningCode;
  message_sv: string;
  message_en: string;
  /** The amount the warning is about, when it names one. */
  amount?: number;
}

export interface LossCarryforwardView {
  tax_loss_carryforward_id: string;
  fiscal_period_id: string;
  fiscal_period: { name: string; period_start: string; period_end: string };
  /** The calendar year the fiscal year ends in (the inkomstår on INK2). */
  fiscal_year: number;
  /** INK2S 4.14 a. */
  brought_forward: number;
  source: LossCarryforwardSource;
  result_before_deficit: number | null;
  group_contributions_received: number;
  /** INK2S 4.14 b. */
  amount_block_reduction: number;
  amount_block_manual: boolean;
  /** INK2S 4.14 c. */
  group_block_reduction: number;
  group_block_manual: boolean;
  /** 4.14 a less 4.14 b and 4.14 c: what the year's tax adjustments deduct. */
  deductible: number;
  /** INK2S 4.15 when positive, 4.16 when negative; null while the result is unknown. */
  taxable_result: number | null;
  /** To the next year's 4.14 a; null while the result is unknown. */
  carried_forward: number | null;
  ownership_change: null | {
    date: string;
    source: OwnershipChangeSource;
    amount_block: boolean;
    acquisition_cost: number | null;
    capital_contributions: number;
    /** 300 % of the utgift less tillskott (40:15-16), when the utgift is known. */
    amount_block_limit: number | null;
    group_block: boolean;
    group_block_last_year: number | null;
  };
  /** Whether a koncernbidragsspärr covers this year (its own change or an earlier one). */
  group_block_active: boolean;
  note: string | null;
  document_id: string | null;
  tax_assessment_notice_id: string | null;
  updated_at: string | null;
  warnings: LossCarryforwardWarning[];
}
