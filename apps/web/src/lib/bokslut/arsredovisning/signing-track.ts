// Stub of Accounted's src/lib/bokslut/arsredovisning/signing-track.ts (closing.api.10) for the årsredovisning page
// (bookkeeping.delta.01): the ArsredovisningSigningTrack type copied, deriveArsredovisningSigningTrack throws.
// Closing replaces it with its port. Row: docs/port/manifest/stubs/bookkeeping.csv.

import { PortStub } from "@/lib/port-stub";
import type { SigningRequestView } from "@/lib/signing/requests";
import type { SignatureRequest } from "./signature-service";

export type ArsredovisningSigningTrack =
  /** Nothing signed and nothing open: either way is still open. */
  | { kind: "none" }
  /** A BankID request is open (`open`), or a BankID signature filled a slot. */
  | { kind: "bankid"; open: SigningRequestView | null }
  /** A slot carries evidence recorded by hand (paper, another e-signature service). */
  | { kind: "manual" };

type Slot = Pick<
  SignatureRequest,
  "id" | "status" | "signing_method" | "annual_report_version_id"
> & {
  role?: string;
};

export function deriveArsredovisningSigningTrack(
  _allSlots: readonly Slot[],
  _requests: readonly SigningRequestView[],
): ArsredovisningSigningTrack {
  throw new PortStub(
    "src/lib/bokslut/arsredovisning/signing-track.ts:deriveArsredovisningSigningTrack",
  );
}
