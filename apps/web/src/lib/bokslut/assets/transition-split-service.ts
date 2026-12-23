// Types-only stub of Accounted's src/lib/bokslut/assets/transition-split-service.ts for the year-end cards
// (bookkeeping.web.10). Closing owns the file and replaces this copy with its port. Row:
// docs/port/manifest/stubs/bookkeeping.csv.

import type { AssetCategory } from "@/types";

/** Where an asset stands for the 35.18 split. */
export type TransitionSplitStatus =
  /** Split at the transition; can still be changed or undone. */
  | "split"
  /** Already on components (registered as a K3 asset); nothing to do. */
  | "components"
  /** One plan as under K2: can be split. */
  | "plain"
  /** Depreciation posted from the transition on: storno it before splitting. */
  | "later_depreciation_posted";

export interface TransitionSplitCandidate {
  asset_id: string;
  name: string;
  category: AssetCategory | "land";
  acquisition_date: string;
  status: TransitionSplitStatus;
  cost: number;
  /** Accumulated depreciation at the transition. */
  accumulated: number;
  carrying_amount: number;
  /** Months of use before the transition (the useful lives must exceed it). */
  months_used: number;
  /** The split as made, for a split asset. */
  components: Array<{
    name: string;
    carrying_amount: number;
    useful_life_months: number | null;
    salvage_value: number;
  }>;
}
