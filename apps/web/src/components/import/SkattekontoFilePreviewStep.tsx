"use client";

import type { SkattekontoFileParseResult } from "@/lib/import/skattekonto-file/types";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/SkattekontoFilePreviewStep.tsx (import_export.web.04)
 * for the import page (import_export.web.01), with its props. Rendering it throws until its chunk ports it.
 * Row: docs/port/manifest/stubs/import_export.csv.
 */
interface SkattekontoFilePreviewStepProps {
  parseResult: SkattekontoFileParseResult;
  duplicateIndexes: number[];
  promotionIndexes: number[];
  orgNumberMismatch: boolean;
  isLoading: boolean;
  onExecute: () => void;
  onBack: () => void;
}

export default function SkattekontoFilePreviewStep(
  _props: SkattekontoFilePreviewStepProps,
): never {
  throw new PortStub(
    "src/components/import/SkattekontoFilePreviewStep.tsx:default",
  );
}
