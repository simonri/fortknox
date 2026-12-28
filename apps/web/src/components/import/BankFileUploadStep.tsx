"use client";

import type { BankFileFormatId } from "@/lib/import/bank-file/types";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/BankFileUploadStep.tsx (import_export.web.02)
 * for the import page (import_export.web.01), with its props. Rendering it throws until its chunk ports it.
 * Row: docs/port/manifest/stubs/import_export.csv.
 */
interface BankFileUploadStepProps {
  onFileSelect: (file: File, formatOverride?: BankFileFormatId) => void;
  isLoading: boolean;
  error: string | null;
  errorTitle?: string | null;
  detectedFormat?: string | null;
  detectedFormatName?: string | null;
  /** The uploaded file was recognized as a Skatteverket skattekontoutdrag. */
  skattekontoDetected?: boolean;
}

export default function BankFileUploadStep(
  _props: BankFileUploadStepProps,
): never {
  throw new PortStub("src/components/import/BankFileUploadStep.tsx:default");
}
