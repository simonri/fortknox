"use client";

import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/OpeningBalanceRowEditor.tsx (import_export.web.03), with its exported
 * types and props, for CorrectOpeningBalanceDialog (bookkeeping, ported early by bookkeeping.web.01). Rendering it
 * throws until import_export ports it. Row: docs/port/manifest/stubs/bookkeeping.csv.
 */
export interface EditableRow {
  id: string;
  account_number: string;
  account_name: string;
  debit_amount: number;
  credit_amount: number;
  validation_errors: string[];
  bas_match: string | null;
}

export interface OpeningBalanceEditorState {
  rows: EditableRow[];
  totals: { debit: number; credit: number; diff: number; isBalanced: boolean };
  /** Balanced, no row errors, and at least two lines: safe to book/correct. */
  canSubmit: boolean;
}

interface OpeningBalanceRowEditorProps {
  /** Seed rows. Read once on mount (later prop changes are ignored: remount
   *  via `key` or a conditional render to reset the grid). */
  initialRows: EditableRow[];
  /** Fires whenever rows / totals / validity change. Held in a ref internally,
   *  so it does NOT need to be referentially stable: passing an inline arrow
   *  is safe and will not cause an update-loop. */
  onChange: (state: OpeningBalanceEditorState) => void;
}

export default function OpeningBalanceRowEditor(
  _props: OpeningBalanceRowEditorProps,
): never {
  throw new PortStub(
    "src/components/import/OpeningBalanceRowEditor.tsx:default",
  );
}
