"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Non-throwing stub of src/components/signing/use-signing-availability.ts (corporate.web.05, row in
 * docs/port/manifest/stubs/tenancy.csv): whether BankID signing is switched on for the company (its rollout and a
 * wired provider). Answers off until corporate ports the hook and its route, as for a company signing is not
 * offered to.
 */
export function useSigningAvailability(): { offered: boolean } {
  markPortStub(
    "src/components/signing/use-signing-availability.ts:useSigningAvailability",
  );
  return { offered: false };
}
