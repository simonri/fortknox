"use client";

import { useCallback, useState } from "react";

/**
 * Port of Accounted's src/components/bank-feed/use-bank-connect-flow.ts (banking.web.09), ported ahead by
 * tenancy.delta.05 for the bank settings section (BankingSettingsContent): the hook is plain state. The flow-mode and
 * return-target types it names live in banking's unported flow-steps.ts, connect-flow-reducer.ts and
 * lib/bank-feed/return-url.ts and are written here as their string shapes until banking ports them.
 * Row: docs/port/manifest/stubs/tenancy.csv.
 */

type FlowMode = string;
type BankConnectReturnSurface = string;
type BankConnectReturnTarget = string;

export interface BankConnectOptions {
  /** Shown on the switch intro: "Gör det senast {date}" (ISO date). */
  deadline?: string | null;
  [option: string]: unknown;
}

export interface BankConnectSession {
  /** Changes on every open, so the dialog starts from a clean state each time. */
  key: number;
  mode: FlowMode;
  options: BankConnectOptions;
  /**
   * The entry point this flow belongs to: where a bank's own page sends the
   * browser back. Null when the surface has no page of its own.
   */
  returnTo: BankConnectReturnTarget | null;
}

export interface BankConnectFlow {
  session: BankConnectSession | null;
  isOpen: boolean;
  /** Open Koppla banken: a new connection, a switch from an Enable Banking row, a renewal of an Open Payments row, or a resume for the second signatory or a return from the bank. */
  open: (mode: FlowMode, options?: BankConnectOptions) => void;
  close: () => void;
}

/**
 * The state behind one Koppla banken dialog: where it was opened from and
 * in which mode. Entry points (settings rows, onboarding, later the worklist
 * and a banner) call `open(mode, options)` and render
 * `<BankConnectDialog flow={flow} />` once. `returnTo` names the entry
 * point's own page, so a bank that signs on its own page can come back to it.
 */
export function useBankConnectFlow(
  returnTo: BankConnectReturnSurface | null = null,
): BankConnectFlow {
  const [session, setSession] = useState<BankConnectSession | null>(null);
  const open = useCallback(
    (mode: FlowMode, options: BankConnectOptions = {}) => {
      setSession({ key: Date.now(), mode, options, returnTo });
    },
    [returnTo],
  );
  const close = useCallback(() => setSession(null), []);
  return { session, isOpen: session !== null, open, close };
}
