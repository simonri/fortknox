"use client";

import type { ReactNode } from "react";
import { PortStub } from "@/lib/port-stub";

interface SigningRequestsListProps {
  /** Bumped by the page when a request was sent from its top bar: the list reads again. */
  reloadSignal?: number;
  /** The page's one line about its own action (an upload running, refused, kept); it takes the place of the list's refresh line. */
  notice?: ReactNode;
  /** The page's primary, offered where the first row would be while there is nothing to list. Without it the empty list points to the archive. */
  emptyOffer?: { description: string; action: ReactNode };
}

/**
 * Stub of Accounted's src/components/signing/SigningRequestsList.tsx (corporate.web.04 part 3) with its props, for
 * SigningRequestsHome: rendering throws. Row: docs/port/manifest/stubs/corporate.csv.
 */
export function SigningRequestsList(_props: SigningRequestsListProps): never {
  throw new PortStub(
    "src/components/signing/SigningRequestsList.tsx:SigningRequestsList",
  );
}
