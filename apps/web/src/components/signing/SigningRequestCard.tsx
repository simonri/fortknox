"use client";

import { PortStub } from "@/lib/port-stub";
import type { SigningRequestView } from "@/lib/signing/requests";

interface SigningRequestCardProps {
  request: SigningRequestView;
  /** Signing is open here: remind is offered only then (a new link nobody can use helps no one). */
  available: boolean;
  /** Something changed (reminded, cancelled): read the requests again. */
  onChanged: () => void;
  /** The request's title and state line; off where the row above already says them (the Signeringar list). */
  showHeading?: boolean;
}

/**
 * Stub of Accounted's src/components/signing/SigningRequestCard.tsx (corporate.web.04) with its props, for the
 * årsredovisning's BankID signing (closing.web.02). Corporate replaces it with its port. Row:
 * docs/port/manifest/stubs/closing.csv.
 */
export function SigningRequestCard(_props: SigningRequestCardProps): never {
  throw new PortStub(
    "src/components/signing/SigningRequestCard.tsx:SigningRequestCard",
  );
}
