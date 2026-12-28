"use client";

import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/SIEUploadStep.tsx (import_export.web.04)
 * for the import page (import_export.web.01), with its props. Rendering it throws until its chunk ports it.
 * Row: docs/port/manifest/stubs/import_export.csv.
 */
interface SIEUploadStepProps {
  onFileSelect: (file: File) => void;
  isLoading: boolean;
  error: string | null;
  errorType?:
    | "duplicate"
    | "duplicate_period"
    | "validation"
    | "parse"
    | "network";
  validationErrors?: string[];
  validationWarnings?: string[];
  duplicateImportId?: string | null;
  onReplace?: (importId: string) => Promise<void>;
  isReplacing?: boolean;
}

export default function SIEUploadStep(_props: SIEUploadStepProps): never {
  throw new PortStub("src/components/import/SIEUploadStep.tsx:default");
}
