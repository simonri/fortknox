"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Non-throwing stub of src/components/signing/use-signing-availability.ts (corporate.web.05, rows in
 * docs/port/manifest/stubs/tenancy.csv and bookkeeping.csv): whether BankID signing is switched on for the company
 * (its rollout and a wired provider), with the available and arsredovisning answers of Accounted's
 * SigningAvailability that the årsredovisning page reads (bookkeeping.delta.01). Answers off until corporate ports the
 * hook and its route, as for a company signing is not offered to.
 */
export function useSigningAvailability(): {
  offered: boolean;
  available: boolean;
  arsredovisning: boolean;
} {
  markPortStub(
    "src/components/signing/use-signing-availability.ts:useSigningAvailability",
  );
  return { offered: false, available: false, arsredovisning: false };
}
