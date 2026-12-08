/**
 * Stub of TOTAL_TD_CLASS and ROW_CHECKBOX_HIT_AREA_CLASS from Accounted's src/components/ui/dry-table.tsx
 * (web_shell.web.02, whose port is packages/ui/src/components/dry-table.tsx at the previous pin), with their head
 * values. web_shell brings dry-table.tsx to the pin, exports them from @fortknox/ui/components/dry-table and deletes
 * this file.
 */

/** A Summa or total row's cells: the strong rule above, the value in the strong ink. */
export const TOTAL_TD_CLASS =
  "h-9 py-2 pr-4 border-t-total font-medium text-strong tabular-nums";

// The pointer target of a row selection checkbox: the box stays 16px, its
// ::after reaches 8px past each edge (32px), 12px on touch (40px, the design
// minimum). Rage clicks on list checkboxes were near-misses: a click a few px
// beside the box landed in a cell that swallows clicks (nothing happened) or
// on the row (the row opened instead), and the user clicked again. Exported
// for lists that keep the reveal opacity on a wrapper.
export const ROW_CHECKBOX_HIT_AREA_CLASS =
  "relative after:absolute after:-inset-2 pointer-coarse:after:-inset-3";
