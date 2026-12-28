"use client";

import type { EditableRow } from "@/components/import/OpeningBalanceRowEditor";
import type { ImportNotice } from "@/lib/import/notices";
import type { ParsedOpeningBalanceRow } from "@/lib/import/opening-balance/types";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/OpeningBalanceEditStep.tsx (import_export.web.03)
 * for the import page (import_export.web.01), with its props. Rendering it throws until its chunk ports it.
 * Row: docs/port/manifest/stubs/import_export.csv.
 */
interface OpeningBalanceEditStepProps {
  rows: ParsedOpeningBalanceRow[];
  onContinue: (rows: EditableRow[]) => void;
  onBack: () => void;
  /** What the parser noticed about the file (lib/import/notices.ts). */
  notices?: ImportNotice[];
}

export default function OpeningBalanceEditStep(
  _props: OpeningBalanceEditStepProps,
): never {
  throw new PortStub(
    "src/components/import/OpeningBalanceEditStep.tsx:default",
  );
}
