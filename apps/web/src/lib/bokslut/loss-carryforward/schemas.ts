// Types-only stub of Accounted's src/lib/bokslut/loss-carryforward/schemas.ts for the year-end cards
// (bookkeeping.web.10). Closing owns the file and replaces this copy with its port. Row:
// docs/port/manifest/stubs/bookkeeping.csv.

/** Where a year's deficit brought forward (4.14 a) came from. */
export type LossCarryforwardSource =
  | "manual"
  | "ink2_history"
  | "tax_assessment"
  | "computed";

/** Who stated an ownership change: the user today, a share register later. */
export type OwnershipChangeSource = "manual" | "aktiebok";
