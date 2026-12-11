"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/bank-feed/use-open-payments-availability.ts (banking.web.09), for the bank
 * settings section (BankingSettingsContent, tenancy.delta.05). It answers 'unavailable', what Accounted answered for
 * a company not switched on to Open Payments: the Open Payments entry points stay hidden and the Enable Banking
 * surfaces stand as before. banking replaces it with the port. Row: docs/port/manifest/stubs/tenancy.csv.
 */

export type OpenPaymentsStatus = "loading" | "available" | "unavailable";

/** A bank Open Payments can reach (banking's open-payments-client.ts names its fields). */
export type OpenPaymentsBank = Record<string, unknown>;

export interface OpenPaymentsAvailabilityState {
  status: OpenPaymentsStatus;
  /** The banks, once available. */
  banks: OpenPaymentsBank[] | null;
  /** Ask again (after a connection changed nothing about availability, this is rarely needed). */
  refresh: () => void;
}

const noop = () => {};

export function useOpenPaymentsAvailability(): OpenPaymentsAvailabilityState {
  markPortStub(
    "src/components/bank-feed/use-open-payments-availability.ts:useOpenPaymentsAvailability",
  );
  return { status: "unavailable", banks: null, refresh: noop };
}
