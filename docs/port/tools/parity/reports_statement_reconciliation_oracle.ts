/**
 * Oracle for the reconciliation of årets resultat (reports.api.07, record_reports_statement_reconciliation.py): the real
 * reconcileStatements, with the declaration engines and the trial balances under it, over Accounted's report books in its
 * in-memory ledger.
 */
import "./vitest_stand_in";
import { createRequire } from "node:module";
import { resolve } from "node:path";
import { reconcileStatements } from "@/lib/reports/statement-reconciliation";

type Row = Record<string, any>;

// Accounted's test doubles, loaded after the stand-in is in place.
const require = createRequire(import.meta.url);
const accounted = (path: string) => require(resolve(process.cwd(), path));
const { createLedgerFakeDb } = accounted("tests/ledger-fake-db.ts");
const { BOOKS_COMPANY_ID, reportBooks } = accounted(
  "tests/fixtures/report-books.ts",
);

/** One scenario: the books of a form, changed as the case says. The Python test makes the same changes to the same books. */
export async function reconcile(scenario: Row) {
  const tables = reportBooks(scenario.books);
  tables.companies[0].entity_type = scenario.entityType;
  tables.company_settings[0].entity_type = scenario.entityType;
  if (!scenario.settings) tables.company_settings = [];
  const period = tables.fiscal_periods.find(
    (p: Row) => p.id === scenario.period,
  );
  if (!scenario.closingLinked) period.closing_entry_id = null;
  if (scenario.extra.length > 0) {
    const entry = tables.journal_entries.at(-1);
    tables.journal_entries.push({
      ...entry,
      id: "je-extra",
      fiscal_period_id: period.id,
      entry_date: `${period.name}-06-15`,
      description: "Tillägg",
      voucher_number: 9001,
      source_type: "manual",
    });
    scenario.extra.forEach(
      ([account, debit, credit]: [string, number, number], n: number) =>
        tables.journal_entry_lines.push({
          ...tables.journal_entry_lines[0],
          id: `jl-x${n}`,
          journal_entry_id: "je-extra",
          account_number: account,
          debit_amount: debit,
          credit_amount: credit,
        }),
    );
  }
  const db = createLedgerFakeDb({ companyId: BOOKS_COMPANY_ID, tables });
  return reconcileStatements(db.supabase, BOOKS_COMPANY_ID, scenario.period);
}
