// The types of Accounted's src/lib/bokslut/loss-carryforward/schemas.ts that the year-end cards read; the code is
// services/api/src/api/closing/loss_carryforward.py.

/** Where a year's deficit brought forward (4.14 a) came from. */
export type LossCarryforwardSource =
  | "manual"
  | "ink2_history"
  | "tax_assessment"
  | "computed";

/** Who stated an ownership change: the user today, a share register later. */
export type OwnershipChangeSource = "manual" | "aktiebok";
