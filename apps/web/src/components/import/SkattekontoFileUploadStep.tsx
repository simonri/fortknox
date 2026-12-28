"use client";

import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/SkattekontoFileUploadStep.tsx (import_export.web.04)
 * for the import page (import_export.web.01), with its props. Rendering it throws until its chunk ports it.
 * Row: docs/port/manifest/stubs/import_export.csv.
 */
interface SkattekontoFileUploadStepProps {
  onFileSelect: (file: File) => void;
  isLoading: boolean;
  error: string | null;
  errorTitle?: string | null;
}

export default function SkattekontoFileUploadStep(
  _props: SkattekontoFileUploadStepProps,
): never {
  throw new PortStub(
    "src/components/import/SkattekontoFileUploadStep.tsx:default",
  );
}
