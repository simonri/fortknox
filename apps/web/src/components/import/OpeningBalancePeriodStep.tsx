"use client";

import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/OpeningBalancePeriodStep.tsx (import_export.web.03)
 * for the import page (import_export.web.01), with its props. Rendering it throws until its chunk ports it.
 * Row: docs/port/manifest/stubs/import_export.csv.
 */
interface EditableRow {
  id: string;
  account_number: string;
  account_name: string;
  debit_amount: number;
  credit_amount: number;
}

interface OpeningBalancePeriodStepProps {
  rows: EditableRow[];
  /** `replace` is true when the selected period already has opening balances
   *  (the existing IB verifikat will be stornoed and replaced). */
  onExecute: (fiscalPeriodId: string, replace: boolean) => void;
  onBack: () => void;
  isLoading: boolean;
  error: string | null;
}

export default function OpeningBalancePeriodStep(
  _props: OpeningBalancePeriodStepProps,
): never {
  throw new PortStub(
    "src/components/import/OpeningBalancePeriodStep.tsx:default",
  );
}
