// Stub of Accounted's src/components/signing/signer-fields.ts (corporate.web.05) for the årsredovisning's BankID signing
// (closing.web.02): the address pattern is the original value, the personnummer check throws. Corporate replaces it with
// its port. Row: docs/port/manifest/stubs/closing.csv.

import { PortStub } from "@/lib/port-stub";

export const SIGNER_EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

/** A typed personnummer the server would take: 10 or 12 digits with a valid check digit. */
export function personalNumberValid(_value: string): boolean {
  throw new PortStub(
    "src/components/signing/signer-fields.ts:personalNumberValid",
  );
}
