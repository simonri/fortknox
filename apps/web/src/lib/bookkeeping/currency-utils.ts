import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/bookkeeping/currency-utils.ts resolveSekAmount (ledger.api.08), which
 * BookDirectlyDialog (integrations_core.web.03) uses to rank and show foreign bank rows in kronor.
 */
export function resolveSekAmount(
  _amount: number,
  _amountSek: number | null | undefined,
  _currency: string | null | undefined,
  _exchangeRate: number | null | undefined,
): number {
  throw new PortStub("src/lib/bookkeeping/currency-utils.ts:resolveSekAmount");
}
