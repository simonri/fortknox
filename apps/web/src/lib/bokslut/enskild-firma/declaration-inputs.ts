// The web half of Accounted's src/lib/bokslut/enskild-firma/declaration-inputs.ts: NeDeclarationInputs, z.infer of
// NeDeclarationInputsSchema spelled out. The API validates, loads and saves it (api/closing/ne_declaration_inputs.py).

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
