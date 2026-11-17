"use client";

import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/dimensions/DimensionCombobox.tsx (ledger.web.01), with its props, for the value
 * picker of EditAccountDialog's "Lägg till regel" form (bookkeeping.web.03). Rendering it throws until ledger ports it;
 * it renders only after a default or fixed rule type is picked on a company with dimensions enabled. Row:
 * docs/port/manifest/stubs/bookkeeping.csv.
 */
interface DimensionComboboxBaseProps {
  /** SIE dimension number as a string ('1' = kostnadsställe, '6' = projekt). */
  sieDimNo: string;
  /** Selected object code, or null when the line carries no value for this dim. */
  value: string | null;
  onChange: (code: string | null) => void;
  disabled?: boolean;
  /** Extra classes merged into the trigger Input (callers pass `h-8` for dense rows). */
  className?: string;
  /**
   * Offer "Skapa ny" for a typed code the registry lacks (default true). A
   * report filter only reads the registry, so it passes false.
   */
  allowCreate?: boolean;
}

type ArchivedValues =
  | { includeArchived?: false; archivedLabel?: never }
  | { includeArchived: true; archivedLabel: string };

type DimensionComboboxProps = DimensionComboboxBaseProps & ArchivedValues;

export default function DimensionCombobox(
  _props: DimensionComboboxProps,
): never {
  throw new PortStub("src/components/dimensions/DimensionCombobox.tsx:default");
}
