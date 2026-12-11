"use client";

import { useCallback, useState } from "react";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/bank-feed/SignatoryLinkDialog.tsx (banking.web.08), for the Kopplingar section
 * (ConnectionsSettingsContent, tenancy.delta.06). The flow hook is plain state and copied as the TS has it; the dialog
 * renders nothing. The Kopplingar section mounts it only while Open Payments is available, which the stubbed
 * availability hook never reports. banking replaces it with the port. Row: docs/port/manifest/stubs/tenancy.csv.
 */

export interface SignatoryLinkOptions {
  /** The bank the link is for, when the row names one. */
  bank?: { bic: string | null; name: string | null } | null;
  /** The connection the new one takes over from (a switch from Enable Banking, or a renewal). */
  replaceConnectionId?: string | null;
}

export interface SignatoryLinkFlow {
  session: { key: number; options: SignatoryLinkOptions } | null;
  open: (options?: SignatoryLinkOptions) => void;
  close: () => void;
}

/** The state behind one Skicka länk till firmatecknare dialog; entry points call `open(options)` and render the dialog once. */
export function useSignatoryLinkFlow(): SignatoryLinkFlow {
  const [session, setSession] = useState<SignatoryLinkFlow["session"]>(null);
  const open = useCallback(
    (options: SignatoryLinkOptions = {}) =>
      setSession({ key: Date.now(), options }),
    [],
  );
  const close = useCallback(() => setSession(null), []);
  return { session, open, close };
}

export function SignatoryLinkDialog(_props: { flow: SignatoryLinkFlow }) {
  markPortStub(
    "src/components/bank-feed/SignatoryLinkDialog.tsx:SignatoryLinkDialog",
  );
  return null;
}
