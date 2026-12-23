"use client";

// Stub of Accounted's src/components/bokslut/ArsredovisningBankIdSigning.tsx (closing.web.02) for the årsredovisning
// page (bookkeeping.delta.01). useVersionSigningRequests runs on every render, so it must not throw (markPortStub):
// it answers no requests, as the original does when they cannot be read. The panel throws on render. Closing replaces
// it with its port. Row: docs/port/manifest/stubs/bookkeeping.csv.

import type { SignatureRequest } from "@/lib/bokslut/arsredovisning/signature-service";
import type { ArsredovisningSigningTrack } from "@/lib/bokslut/arsredovisning/signing-track";
import { markPortStub, PortStub } from "@/lib/port-stub";
import type { SigningRequestView } from "@/lib/signing/requests";

/**
 * The BankID signing requests of one locked version, newest first; null
 * while they load.
 */
export function useVersionSigningRequests(
  _versionId: string | null,
  _reloadKey: number,
): SigningRequestView[] | null {
  markPortStub(
    "src/components/bokslut/ArsredovisningBankIdSigning.tsx:useVersionSigningRequests",
  );
  return [];
}

interface ArsredovisningBankIdSigningProps {
  fiscalPeriodId: string;
  /** The locked version (ready_for_signature) the board signs. */
  versionId: string;
  /** The version's slots, in roster order. */
  slots: SignatureRequest[];
  /** The version's BankID signing requests (useVersionSigningRequests); null while loading. */
  requests: SigningRequestView[] | null;
  track: ArsredovisningSigningTrack;
  /** Signing is open here (GET /api/signing/availability). */
  available: boolean;
  /** A request was sent, reminded or cancelled: read the slots and the requests again. */
  onChanged: () => void;
}

export function ArsredovisningBankIdSigning(
  _props: ArsredovisningBankIdSigningProps,
): never {
  throw new PortStub(
    "src/components/bokslut/ArsredovisningBankIdSigning.tsx:ArsredovisningBankIdSigning",
  );
}
