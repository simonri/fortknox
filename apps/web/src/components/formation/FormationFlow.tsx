"use client";

import { PortStub } from "@/lib/port-stub";

/** lib/formation/store.ts FormationView, as GET /formation answers it; the answers are typed with the port. */
export interface FormationView {
  id: string;
  status: string;
  answers: Record<string, unknown>;
  ready: boolean;
  submittedAt: string | null;
  deedDate: string | null;
  companyId: string | null;
  setUpAt: string | null;
}

/**
 * Stub of Accounted's src/components/formation/FormationFlow.tsx (corporate.web.04), for its page (corporate.web.01): rendering throws. Row:
 * docs/port/manifest/stubs/corporate.csv.
 */
export function FormationFlow(_props: {
  initial: FormationView | null;
  ticEnabled: boolean;
  shareholderAgreement: boolean;
}): never {
  throw new PortStub(
    "src/components/formation/FormationFlow.tsx:FormationFlow",
  );
}
