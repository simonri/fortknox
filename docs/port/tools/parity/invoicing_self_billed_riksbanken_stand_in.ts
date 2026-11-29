/**
 * The `@/lib/currency/riksbanken` that invoicing_self_billed_oracle.ts hands lib/invoices/self-billed-sale.ts:
 * fetchExchangeRate answers the oracle's current rate row (null = Riksbanken has none) and records the date it was
 * asked for; convertToSEK is Accounted's own.
 */

export { convertToSEK } from "@/lib/currency/riksbanken";

type OracleState = {
  rate: { rate: number; date: string } | null;
  askedFor: string | null;
};

function state(): OracleState {
  return (globalThis as unknown as { __selfBilledOracle: OracleState })
    .__selfBilledOracle;
}

export async function fetchExchangeRate(
  _currency: string,
  date: Date,
): Promise<{ rate: number; date: string } | null> {
  state().askedFor = date.toISOString();
  return state().rate;
}
