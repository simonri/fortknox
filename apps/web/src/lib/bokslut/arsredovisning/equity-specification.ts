// Types of the specification of changes in equity, for the årsredovisning page and K3DisclosureEditor (closing.web.02):
// copied from Accounted's src/lib/bokslut/arsredovisning/equity-specification.ts. The builder is
// api/annual_report/equity_specification.py.

import type { EquityMovementKind } from "./equity-kinds";

export interface EquityPostYear {
  concept: string;
  label: string;
  bound: boolean;
  opening: number;
  /** Non-zero movements only, credit-positive. */
  movements: Partial<Record<EquityMovementKind, number>>;
  closing: number;
}

export interface UnclassifiedEquityEntry {
  journal_entry_id: string;
  voucher: string | null;
  entry_date: string;
  description: string | null;
  /** The verifikat's net effect on equity, credit-positive. */
  amount: number;
  concepts: string[];
}

export interface EquitySpecificationYear {
  fiscal_period_id: string;
  name: string;
  period_start: string;
  period_end: string;
  posts: EquityPostYear[];
  totals: {
    opening: number;
    movements: Partial<Record<EquityMovementKind, number>>;
    closing: number;
  };
  /** The year's result or an omföring was derived (the year was never closed in these books). */
  derived: boolean;
  /** Verifikat in 'ovrigt': the user should classify them. */
  unclassified: UnclassifiedEquityEntry[];
  /** Verifikat the user classified (the overrides), so the choice can be seen
   *  and changed. Absent when there are none. */
  user_classified?: Array<
    UnclassifiedEquityEntry & { kind: EquityMovementKind }
  >;
}

export interface EquitySpecification {
  /** Where the årsredovisning prints it (K3 3.10 allows both; default förvaltningsberättelsen). */
  placement: "management_report" | "separate_statement";
  current: EquitySpecificationYear;
  /** The jämförelseår, when its trial balance and verifikat could be read. */
  previous: EquitySpecificationYear | null;
  /** Kinds with a movement in either year, in presentation order. */
  kinds: EquityMovementKind[];
  /**
   * 'k2' on a report that prints the K2 taxonomy's row labels
   * (equityMovementLabel). Absent on a K3 report, and on a K2 report built
   * before those labels existed: a locked version keeps the row labels it
   * was signed with.
   */
  row_labels?: "k2";
  warnings: string[];
  /** Where the books and the balance sheet disagree (empty when they tie). */
  integrity_issues: string[];
}
