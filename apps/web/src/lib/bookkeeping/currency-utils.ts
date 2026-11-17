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

/**
 * Stub of currency-utils.ts buildCurrencyMetadata (ledger.api.08): the money leg's currency fields, which
 * proposal-lines.ts proposalLinesToFormLines stamps on the settlement line (TemplateBookDialog's static-template
 * kontering, bookkeeping.web.01).
 */
export function buildCurrencyMetadata(
  _currency: string | null | undefined,
  _amountInCurrency: number | null | undefined,
  _exchangeRate: number | null | undefined,
): {
  currency?: string;
  amount_in_currency?: number;
  exchange_rate?: number;
} {
  throw new PortStub(
    "src/lib/bookkeeping/currency-utils.ts:buildCurrencyMetadata",
  );
}
