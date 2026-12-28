"use client";

import type { DetectedColumns } from "@/lib/import/opening-balance/types";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/OpeningBalanceColumnMappingStep.tsx (import_export.web.03)
 * for the import page (import_export.web.01), with its props. Rendering it throws until its chunk ports it.
 * Row: docs/port/manifest/stubs/import_export.csv.
 */
interface OpeningBalanceColumnMappingStepProps {
  headers: string[];
  previewRows: string[][];
  detectedColumns: DetectedColumns;
  onConfirm: (columns: DetectedColumns) => void;
  onBack: () => void;
}

export default function OpeningBalanceColumnMappingStep(
  _props: OpeningBalanceColumnMappingStepProps,
): never {
  throw new PortStub(
    "src/components/import/OpeningBalanceColumnMappingStep.tsx:default",
  );
}
