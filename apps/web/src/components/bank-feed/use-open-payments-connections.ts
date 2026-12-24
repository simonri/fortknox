"use client";

import { markPortStub } from "@/lib/port-stub";
import type { BankConnectionStatus } from "@/types";
import type { ConnectionKind } from "./connection-kind";

/**
 * Stub of Accounted's src/components/bank-feed/use-open-payments-connections.ts (banking.web.09), for the bank
 * settings section (BankingSettingsContent, tenancy.delta.05). It answers no connections, so the section shows what
 * Accounted showed a company without an Open Payments connection. banking replaces it with the port.
 * Row: docs/port/manifest/stubs/tenancy.csv.
 */

/** A bank_connections row as the settings rows read it: identity, state and which service reads it. */
export interface BankConnectionRow {
  id: string;
  bank_name: string | null;
  provider: string | null;
  status: BankConnectionStatus;
  consent_expires: string | null;
  kind: ConnectionKind;
}

export interface BankConnectionsState {
  /** Null until the first read answered. */
  rows: BankConnectionRow[] | null;
  openPayments: BankConnectionRow[];
  enableBanking: BankConnectionRow[];
  refresh: () => void;
}

const NONE: BankConnectionRow[] = [];
const noop = () => {};

export function useOpenPaymentsConnections(
  _companyId: string | null,
): BankConnectionsState {
  markPortStub(
    "src/components/bank-feed/use-open-payments-connections.ts:useOpenPaymentsConnections",
  );
  return { rows: NONE, openPayments: NONE, enableBanking: NONE, refresh: noop };
}
