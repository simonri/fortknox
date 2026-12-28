"use client";

import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/BankDepositSpecStep.tsx (import_export.web.06)
 * for the import page (import_export.web.01), with its props. Rendering it throws until its chunk ports it.
 * Row: docs/port/manifest/stubs/import_export.csv.
 */
interface BankDepositSpecStepProps {
  /** The BG Max or camt.054 file the bank-file parse recognized (crm#1170, crm#1883). */
  file: File;
  onNewImport: () => void;
}

export default function BankDepositSpecStep(
  _props: BankDepositSpecStepProps,
): never {
  throw new PortStub("src/components/import/BankDepositSpecStep.tsx:default");
}
