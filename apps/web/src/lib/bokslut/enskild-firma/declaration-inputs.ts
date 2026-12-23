// Types-only stub of Accounted's src/lib/bokslut/enskild-firma/declaration-inputs.ts (closing.api.05):
// NeDeclarationInputs, z.infer of NeDeclarationInputsSchema spelled out, for EfDeclarationSection
// (bookkeeping.delta.08). The schema and the load/save stay on the server. Row: docs/port/manifest/stubs/bookkeeping.csv.

/**
 * What an enskild firma's owner enters for the NE-bilaga's sida 2, kept per
 * räkenskapsår in ne_declaration_inputs: the year-end preview's input
 * (EfDeclarationPreviewInput) without the legal-form hint. Every figure is
 * optional: an empty one means not entered, which the preview reports.
 */
export interface NeDeclarationInputs {
  category?: "full" | "pensioner" | "passive";
  kapitalunderlag?: number;
  sparatFordelningsbelopp?: number;
  expansionsfondKapitalunderlag?: number;
  priorYearSchablonavdrag?: number;
  priorYearActualCharged?: number;
  pfondDesiredAmount?: number;
  pfondExistingFonder?: Array<{ cohort_year: number; balance: number }>;
  expansionsfondExistingBalance?: number;
  expansionsfondDesiredChange?: number;
}
