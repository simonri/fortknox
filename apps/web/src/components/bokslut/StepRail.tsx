"use client";

// Stub of Accounted's src/components/bokslut/StepRail.tsx (closing.web.02), which the årsredovisning page
// (bookkeeping.delta.01) renders: the props kept, rendering throws. Closing replaces it with its port. Row:
// docs/port/manifest/stubs/bookkeeping.csv.

import { PortStub } from "@/lib/port-stub";

export interface StepRailStep {
  key: string;
  label: string;
  state: "done" | "current" | "upcoming";
  /** Short status under the label ("klart", "3 fel"). */
  sub?: string | null;
  /** The sub reads as an attention line (ochre), e.g. a blocker count. */
  warn?: boolean;
}

interface StepRailProps {
  steps: StepRailStep[];
  ariaLabel: string;
  /** Steps without a handler, or for which `canSelect` is false, are inert. */
  onSelect?: (key: string) => void;
  canSelect?: (step: StepRailStep, index: number) => boolean;
  /** Tighter gaps for rails with many steps. */
  compact?: boolean;
  className?: string;
}

export function StepRail(_props: StepRailProps): never {
  throw new PortStub("src/components/bokslut/StepRail.tsx:StepRail");
}
