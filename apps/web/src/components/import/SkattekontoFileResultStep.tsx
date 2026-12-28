"use client";

import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/SkattekontoFileResultStep.tsx (import_export.web.04)
 * for the import page (import_export.web.01), with its props. Rendering it throws until its chunk ports it.
 * Row: docs/port/manifest/stubs/import_export.csv.
 */
export interface SkattekontoFileImportResult {
  imported: number;
  duplicates: number;
  promoted: number;
  errors: number;
}

interface SkattekontoFileResultStepProps {
  result: SkattekontoFileImportResult;
  onNewImport: () => void;
}

export default function SkattekontoFileResultStep(
  _props: SkattekontoFileResultStepProps,
): never {
  throw new PortStub(
    "src/components/import/SkattekontoFileResultStep.tsx:default",
  );
}
