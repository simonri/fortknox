"use client";

import type { ImportNotice } from "@/lib/import/notices";
import type { SourceChartSummary } from "@/lib/import/source-chart/apply-source-chart";
import type { AccountMapping } from "@/lib/import/types";
import { PortStub } from "@/lib/port-stub";
import type { BASAccount } from "@/lib/reference-data/hooks";
import type { AccountVatTreatment } from "@/lib/vat/account-vat-treatment";

/**
 * Stub of Accounted's src/components/import/AccountMappingStep.tsx (import_export.web.02), with its props, for the
 * migration wizard's mapping step (ArcimMigrationWorkspace, integrations_core.web.02). Rendering it throws until the
 * import_export module ports the step.
 */
interface AccountMappingStepProps {
  mappings: AccountMapping[];
  basAccounts: BASAccount[];
  onMappingChange: (
    sourceAccount: string,
    targetAccount: string,
    targetName: string,
  ) => void;
  onVatTreatmentChange: (
    sourceAccount: string,
    treatment: AccountVatTreatment | null,
    rate: number | null,
  ) => void;
  /** Accept the suggested VAT treatment for every unreviewed row at once. */
  onConfirmAllVatTreatments: () => void;
  onSourceChartSelected?: (file: File) => void;
  sourceChart?: {
    summary: SourceChartSummary;
    notices: ImportNotice[];
  } | null;
  onContinue: () => void;
  onBack: () => void;
}

export default function AccountMappingStep(
  _props: AccountMappingStepProps,
): never {
  throw new PortStub("src/components/import/AccountMappingStep.tsx:default");
}
