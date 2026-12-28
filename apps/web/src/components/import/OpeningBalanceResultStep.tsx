"use client";

import type { OpeningBalanceExecuteResult } from "@/lib/import/opening-balance/types";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/OpeningBalanceResultStep.tsx (import_export.web.03)
 * for the import page (import_export.web.01), with its props. Rendering it throws until its chunk ports it.
 * Row: docs/port/manifest/stubs/import_export.csv.
 */
interface OpeningBalanceResultStepProps {
  result: OpeningBalanceExecuteResult;
  onNewImport: () => void;
  /** The user came from a SIE preview: its vouchers are still to be imported. */
  onResumeSieImport?: () => void;
}

export default function OpeningBalanceResultStep(
  _props: OpeningBalanceResultStepProps,
): never {
  throw new PortStub(
    "src/components/import/OpeningBalanceResultStep.tsx:default",
  );
}
