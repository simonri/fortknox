"use client";

import { markPortStub } from "@/lib/port-stub";
import type { BankConnectFlow } from "./use-bank-connect-flow";
import type { BankConnectionRow } from "./use-open-payments-connections";

/**
 * Stub of Accounted's src/components/bank-feed/OpenPaymentsConnectionRows.tsx (banking.web.08), for the Kopplingar
 * section (ConnectionsSettingsContent, tenancy.delta.06), which renders one per Open Payments connection; the
 * stubbed connections hook answers none, so nothing renders it. banking replaces it with the port.
 * Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function OpenPaymentsConnectionRow(_props: {
  connection: BankConnectionRow;
  flow: BankConnectFlow;
  onChanged: () => void;
  canRenew?: boolean;
}) {
  markPortStub(
    "src/components/bank-feed/OpenPaymentsConnectionRows.tsx:OpenPaymentsConnectionRow",
  );
  return null;
}
