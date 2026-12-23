"use client";

// Stub of Accounted's src/components/bokslut/StepSectionHeader.tsx (closing.web.02), which the årsredovisning page
// (bookkeeping.delta.01) renders: the props kept, annualReportStepAnchor and rendering throw. Closing replaces it with
// its port. Row: docs/port/manifest/stubs/bookkeeping.csv.

import type { ReactNode } from "react";
import type { AnnualReportStepKey } from "@/lib/bokslut/arsredovisning/workflow-steps";
import { PortStub } from "@/lib/port-stub";

/** The anchor a rail step scrolls to. */
export function annualReportStepAnchor(_step: AnnualReportStepKey): string {
  throw new PortStub(
    "src/components/bokslut/StepSectionHeader.tsx:annualReportStepAnchor",
  );
}

export function StepSectionHeader(_props: {
  step: AnnualReportStepKey;
  title: string;
  help?: ReactNode;
}): never {
  throw new PortStub(
    "src/components/bokslut/StepSectionHeader.tsx:StepSectionHeader",
  );
}
