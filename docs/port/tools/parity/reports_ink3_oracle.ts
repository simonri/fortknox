/**
 * Oracle for lib/reports/ink3 (record_reports_ink3.py). tables(): every account's INK3R box, the layout read off the 2026P4 field
 * table, and the beskattningsperiod of each month end. empty() and compute(input): computeInk3Underlag over no books and over
 * generated ones.
 */
import { ink3AccountTarget } from "@/lib/reports/ink3/account-mapping";
import {
  INK3_FIELD_TABLES,
  ink3Beskattningsperiod,
} from "@/lib/reports/ink3/field-table";
import {
  computeInk3Underlag,
  type Ink3EngineInput,
} from "@/lib/reports/ink3/ink3-engine";
import {
  INK3_DERIVED_CODES,
  INK3_EXCLUSIVE_PAIRS,
  ink3Layout,
} from "@/lib/reports/ink3/layout";

const table = INK3_FIELD_TABLES["2026P4"];

export function tables() {
  const accounts = Array.from({ length: 9000 }, (_, i) => String(1000 + i));
  const layout = ink3Layout(table);
  return {
    targets: Object.fromEntries(accounts.map((a) => [a, ink3AccountTarget(a)])),
    assets: layout.assetCodes,
    equity_liabilities: layout.equityLiabilityCodes,
    twins: Object.fromEntries(layout.taxableTwin),
    income: layout.incomeStatement,
    surplus: layout.surplusTerms,
    derived: [...INK3_DERIVED_CODES].sort(),
    pairs: INK3_EXCLUSIVE_PAIRS,
    periods: Object.fromEntries(
      Array.from({ length: 12 }, (_, m) => {
        const end = `2026-${String(m + 1).padStart(2, "0")}-28`;
        return [end, ink3Beskattningsperiod(end)];
      }),
    ),
  };
}

const EMPTY = {
  inputs: { allmannyttig: null, accountTreatments: {}, fieldOverrides: {} },
  closedRows: [],
  preClosingRows: [],
  closingAccount: "2069",
  fonder: [],
  closingYear: 2026,
  isClosed: true,
  hasLinkedClosingEntry: false,
};

/** The underlag of a year with nothing in it: what every field says of itself. */
export function empty() {
  return computeInk3Underlag({ table, ...EMPTY });
}

/** The underlag, its fields reduced to what the books and the inputs decide, by code; those still empty left out. */
export function compute(input: Omit<Ink3EngineInput, "table">) {
  const { fields, ...rest } = computeInk3Underlag({ table, ...input });
  const filled = fields
    .filter((f) => f.value || f.computed || f.needsInput || f.accounts.length)
    .map(
      ({
        code,
        value,
        computed,
        source,
        needsInput,
        needsInputReason,
        accounts,
      }) => [
        code,
        { value, computed, source, needsInput, needsInputReason, accounts },
      ],
    );
  return { ...rest, fields: Object.fromEntries(filled) };
}
