// Types-only stub of Accounted's src/lib/bokslut/loss-carryforward/proposal.ts for the year-end cards
// (bookkeeping.web.10). Closing owns the file and replaces this copy with its port. Row:
// docs/port/manifest/stubs/bookkeeping.csv.

import type { FiscalPeriodRef, LossCarryforwardView } from "./register";
import type { LossCarryforwardSource } from "./schemas";

export interface DeficitCandidate {
  source: LossCarryforwardSource;
  /** The deficit to bring forward; null when the source only points at where to read it. */
  amount: number | null;
  /** The fiscal year the figure comes from. */
  fiscal_period_id: string;
  fiscal_period_name: string;
  /** Set for a tax_assessment candidate: the notice to link. */
  tax_assessment_notice_id?: string;
  decision_date?: string;
}

export interface LossCarryforwardProposal {
  fiscal_period: FiscalPeriodRef;
  previous_fiscal_period: FiscalPeriodRef | null;
  /** The year as the register holds it, when it has a row. */
  existing: LossCarryforwardView | null;
  candidates: DeficitCandidate[];
  /** This year's result on INK2S before 4.14, from the books; null when it cannot be computed. */
  result_before_deficit: number | null;
}
