"use client";

import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/bookkeeping/ActivateAccountsDialog.tsx (bookkeeping.web.03), with its props, for
 * the account-activation rail of BookDirectlyDialog (integrations_core.web.03). Rendering it throws until bookkeeping
 * ports it.
 */
export interface ActivateAccountsDialogProps {
  open: boolean;
  accountNumbers: string[];
  onConfirm: () => Promise<void> | void;
  onCancel: () => void;
  onCreateUnknown?: (accountNumber: string) => void;
  confirmLabel?: string;
}

export function ActivateAccountsDialog(
  _props: ActivateAccountsDialogProps,
): never {
  throw new PortStub(
    "src/components/bookkeeping/ActivateAccountsDialog.tsx:ActivateAccountsDialog",
  );
}
