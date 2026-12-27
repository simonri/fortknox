// The web half of Accounted's src/lib/bokslut/arsredovisning/k2-fixed-asset-note.ts: the printed table of a fixed asset
// note. The API builds it (api/annual_report/k2_fixed_asset_note.py).

export type FixedAssetBlockKey = "cost" | "depreciation" | "impairment";

export interface FixedAssetNoteRow {
  /** `block.row`, stable: the iXBRL concept is resolved from it. */
  key: string;
  label: string;
  /** Kronor, positive in the direction the taxonomy's standard label names. */
  amount: number;
  /** What a positive amount does to the block's balance: 1 raises it, -1 lowers it. */
  effect: 1 | -1;
  kind: "opening" | "movement" | "closing";
}

export interface FixedAssetNoteBlock {
  key: FixedAssetBlockKey;
  /**
   * Accumulated avskrivningar and nedskrivningar reduce the redovisat värde:
   * their figures print with the opposite sign.
   */
  contra: boolean;
  rows: FixedAssetNoteRow[];
}

export interface FixedAssetNoteTable {
  /** The balance sheet post (K2 concept); null when the asset's account is in no post. */
  post: string | null;
  label: string;
  blocks: FixedAssetNoteBlock[];
  /** Utgående redovisat värde: anskaffningsvärden less avskrivningar and nedskrivningar. */
  carrying: number;
}
