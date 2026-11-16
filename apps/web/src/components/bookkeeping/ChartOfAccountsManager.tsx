"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/bookkeeping/ChartOfAccountsManager.tsx (bookkeeping.web.03), the whole
 * Kontoplan page body (header with the BAS-version chip, the actions and the chart) that the /chart-of-accounts route
 * (ledger.web.01) renders: renders nothing until the owner ports it. Row: docs/port/manifest/stubs/ledger.csv.
 */
export default function ChartOfAccountsManager() {
  markPortStub("src/components/bookkeeping/ChartOfAccountsManager.tsx:default");
  return null;
}
