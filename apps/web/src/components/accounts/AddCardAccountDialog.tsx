"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/accounts/AddCardAccountDialog.tsx (ledger.web.02), for the Företagskort row of
 * AddAccountMenu (ledger.delta.01). It renders nothing, so the row closes the menu and opens no dialog until
 * ledger.web.02 replaces this file with the port. Row: docs/port/manifest/stubs/ledger.csv.
 */
export default function AddCardAccountDialog(_props: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  markPortStub(
    "src/components/accounts/AddCardAccountDialog.tsx:AddCardAccountDialog",
  );
  return null;
}
