"use client";

import type { SIEAppendPlan } from "@/lib/import/sie-append";
import type { AccountMapping } from "@/lib/import/types";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/SIEExistingYearChoice.tsx (import_export.web.06)
 * for the import page (import_export.web.01), with its props. Rendering it throws until its chunk ports it.
 * Row: docs/port/manifest/stubs/import_export.csv.
 */
export type ExistingYearMode = "block" | "replace" | "append";

interface SIEExistingYearChoiceProps {
  mode: ExistingYearMode;
  onModeChange: (mode: ExistingYearMode) => void;
  /** A verifikat-only file: it can be appended, never replace the year (crm#1049). */
  appendOnly: boolean;
  storagePath: string | null;
  filename: string | null;
  mappings: AccountMapping[];
  includePossibleDuplicates: boolean;
  onIncludePossibleDuplicatesChange: (include: boolean) => void;
  seriesMap: Record<string, string>;
  onSeriesMapChange: (map: Record<string, string>) => void;
  /** The plan as last read, so the review step can hold back a refused append. */
  onPlan: (plan: SIEAppendPlan | null) => void;
}

export function SIEExistingYearChoice(
  _props: SIEExistingYearChoiceProps,
): never {
  throw new PortStub(
    "src/components/import/SIEExistingYearChoice.tsx:SIEExistingYearChoice",
  );
}
