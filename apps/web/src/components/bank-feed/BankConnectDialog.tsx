"use client";

import { markPortStub } from "@/lib/port-stub";
import type { BankConnectFlow } from "./use-bank-connect-flow";

/**
 * Stub of Accounted's src/components/bank-feed/BankConnectDialog.tsx (banking.web.08), for the bank settings section
 * (BankingSettingsContent, tenancy.delta.05), which mounts it only while Open Payments is available, which the
 * stubbed availability hook never reports. It renders nothing; banking replaces it with the port.
 * Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function BankConnectDialog(_props: {
  flow: BankConnectFlow;
  onConnected?: (
    connection: unknown,
    sync: { imported: number } | null,
  ) => void;
}) {
  markPortStub(
    "src/components/bank-feed/BankConnectDialog.tsx:BankConnectDialog",
  );
  return null;
}
