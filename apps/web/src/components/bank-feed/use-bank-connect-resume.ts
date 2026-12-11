"use client";

import { markPortStub } from "@/lib/port-stub";
import type { BankConnectFlow } from "./use-bank-connect-flow";
import type { OpenPaymentsBank } from "./use-open-payments-availability";

/**
 * Stub of Accounted's src/components/bank-feed/use-bank-connect-resume.ts (banking.web.09), for the bank settings
 * section (BankingSettingsContent, tenancy.delta.05). It reopens the Koppla banken flow on a ?bank_connect= return,
 * which only an Open Payments connection started; with the availability stub answering 'unavailable' none is, so it
 * does nothing. banking replaces it with the port. Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function useBankConnectResume(
  _flow: BankConnectFlow,
  _enabled: boolean,
  _banks: readonly OpenPaymentsBank[] | null = null,
): void {
  markPortStub(
    "src/components/bank-feed/use-bank-connect-resume.ts:useBankConnectResume",
  );
}
