"use client";

import type { GenericCSVColumnMapping } from "@/lib/import/bank-file/types";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/BankFileColumnMappingStep.tsx (import_export.web.02)
 * for the import page (import_export.web.01), with its props. Rendering it throws until its chunk ports it.
 * Row: docs/port/manifest/stubs/import_export.csv.
 */
interface BankFileColumnMappingStepProps {
  rawFileContent: string;
  onConfirm: (mapping: GenericCSVColumnMapping) => void;
  onBack: () => void;
}

export default function BankFileColumnMappingStep(
  _props: BankFileColumnMappingStepProps,
): never {
  throw new PortStub(
    "src/components/import/BankFileColumnMappingStep.tsx:default",
  );
}
