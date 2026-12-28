"use client";

import type { ImportPreview, ParseIssue } from "@/lib/import/types";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/SIEPreviewStep.tsx (import_export.web.04)
 * for the import page (import_export.web.01), with its props. Rendering it throws until its chunk ports it.
 * Row: docs/port/manifest/stubs/import_export.csv.
 */
interface SIEPreviewStepProps {
  preview: ImportPreview;
  issues: ParseIssue[];
  missingAccounts: { number: string; name: string }[];
  onCreateAccounts: () => Promise<void>;
  isCreatingAccounts: boolean;
  onContinue: () => void;
  onBack: () => void;
  /**
   * Opens the manual "Ingående balanser" wizard (issue #2082). Offered next to
   * the IB-imbalance acknowledgement so a user who rightly hesitates to book an
   * unexplained amount to 2099 has somewhere to go other than support.
   */
  onOpenManualOpeningBalances?: () => void;
  /**
   * The "only the accounts the file uses" switch (#63): shown when the file
   * defines BAS accounts it never uses. `total` counts the file's mapped
   * definitions, `unused` the unused BAS ones the switch leaves out of the
   * chart, `own` the unused ones outside BAS that it keeps.
   */
  onlyUsedAccounts?: {
    on: boolean;
    onChange: (on: boolean) => void;
    unused: number;
    own: number;
    total: number;
  };
}

export default function SIEPreviewStep(_props: SIEPreviewStepProps): never {
  throw new PortStub("src/components/import/SIEPreviewStep.tsx:default");
}
