"use client";

import { markPortStub } from "@/lib/port-stub";
import type { BankConnectFlow } from "./use-bank-connect-flow";
import type { BankConnectionRow } from "./use-open-payments-connections";

/**
 * Stub of Accounted's src/components/bank-feed/OpenPaymentsBankSection.tsx (banking.web.08), for the bank settings
 * section (BankingSettingsContent, tenancy.delta.05), which mounts it only while Open Payments is available or a
 * connection exists, neither of which the stubbed hooks report. It renders nothing; banking replaces it with the
 * port. Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function OpenPaymentsBankSection(_props: {
  flow: BankConnectFlow;
  connections: BankConnectionRow[];
  onChanged: () => void;
  canConnect: boolean;
}) {
  markPortStub(
    "src/components/bank-feed/OpenPaymentsBankSection.tsx:OpenPaymentsBankSection",
  );
  return null;
}
