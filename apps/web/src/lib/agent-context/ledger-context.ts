// Owner-value stub (RULINGS 1) of the ExplicitRule type of Accounted's src/lib/agent-context/ledger-context.ts
// (agent.api.02), copied for the /rules page (bookkeeping.delta.02) and its HandWrittenRules section. Agent keeps the
// shape when it ports the file. Row: docs/port/manifest/stubs.csv.

/** A rule the company set itself, as the bookkeeping profile gives an explicit rule. */
export interface ExplicitRule {
  rule_name: string;
  match: string;
  account_number: string | null;
  vat_treatment: string | null;
  source: "mapping_rule";
}
