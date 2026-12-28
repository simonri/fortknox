"use client";

import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/OpeningBalanceUploadStep.tsx (import_export.web.03)
 * for the import page (import_export.web.01), with its props. Rendering it throws until its chunk ports it.
 * Row: docs/port/manifest/stubs/import_export.csv.
 */
interface OpeningBalanceUploadStepProps {
  onFileSelect: (file: File) => void;
  isLoading: boolean;
  error: string | null;
  /** Optional action rendered under the error text (e.g. route to the bank importer) */
  errorAction?: { label: string; onClick: () => void };
}

export default function OpeningBalanceUploadStep(
  _props: OpeningBalanceUploadStepProps,
): never {
  throw new PortStub(
    "src/components/import/OpeningBalanceUploadStep.tsx:default",
  );
}
