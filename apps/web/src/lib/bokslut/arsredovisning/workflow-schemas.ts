// Stub of Accounted's src/lib/bokslut/arsredovisning/workflow-schemas.ts (closing.api.03) for the årsredovisning page
// (bookkeeping.delta.01): AUDITOR_OPINIONS and AuditorOpinion as owner values (RULINGS 1), isAuditorRole throws.
// Closing replaces it with its port. Row: docs/port/manifest/stubs/bookkeeping.csv.

import { PortStub } from "@/lib/port-stub";

export const AUDITOR_OPINIONS = [
  "unmodified",
  "modified",
  "avstyrkt_rr_br",
  "avstyrkt_rr",
  "avstyrkt_br",
  "avstyrkt_rr_varken_br",
  "avstyrkt_br_varken_rr",
  "varken_rr_br",
  "varken_rr",
  "varken_br",
] as const;
export type AuditorOpinion = (typeof AUDITOR_OPINIONS)[number];

/** Whether a roster role is one of the revisor's (case and spacing insensitive). */
export function isAuditorRole(_role: string | null | undefined): boolean {
  throw new PortStub(
    "src/lib/bokslut/arsredovisning/workflow-schemas.ts:isAuditorRole",
  );
}
