// Stub of Accounted's src/components/bokslut/DigitalInlamning.tsx (closing.web.01), which the årsredovisning page
// (bookkeeping.web.02) renders. INLAMNING_COMING_SOON is an owner-value stub (RULINGS ruling 1): Accounted computes it as
// !CONNECTED_FILING_PUBLIC_RELEASED, the NEXT_PUBLIC_BOLAGSVERKET_FILING_ENABLED flag, which is off until the Bolagsverket
// integration is approved, so the stub holds the flag-off value (pinned by DigitalInlamning.test.ts); closing wires the
// flag as a FORTKNOX_* build variable. DigitalInlamning throws on render. Row: docs/port/manifest/stubs/bookkeeping.csv.

import { PortStub } from "@/lib/port-stub";

/** Inlämningen till Bolagsverket väntar på avtal + organisationscertifikat
 *  (M0). Tills dess visas hela digital inlämning-sektionen blurrad med en
 *  "Kommer snart"-skylt: endast PDF-nedladdningen på ÅR-sidan är användbar.
 *  Flippa till false när integrationen är godkänd. Importeras också av
 *  ÅR-sidan som blurrar sina Bolagsverket-delar med samma flagga. */
export const INLAMNING_COMING_SOON = true;

export function DigitalInlamning(_props: { periodId: string }): never {
  throw new PortStub(
    "src/components/bokslut/DigitalInlamning.tsx:DigitalInlamning",
  );
}
