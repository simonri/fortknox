/**
 * The `@/lib/currency/riksbanken` that invoicing_match_payment_plan_oracle.ts hands lib/invoices/match-payment-plan.ts.
 * fetchExchangeRate keeps Accounted's own shape up to the network: SEK answers rate 1 without reading the date, any
 * other currency formats the date with toISOString (an Invalid Date throws, as it did) and records the day it was
 * asked for; the answer is the oracle's rate for that currency (absent = Riksbanken has none, "throw" = upstream down).
 */

type OracleState = {
  rates: Record<string, number | "throw" | null>;
  askedFor: string | null;
};

function state(): OracleState {
  return (globalThis as unknown as { __matchPaymentPlanOracle: OracleState })
    .__matchPaymentPlanOracle;
}

export async function fetchExchangeRate(
  currency: string,
  date?: Date,
): Promise<{ currency: string; rate: number; date: string } | null> {
  if (currency === "SEK") {
    return { currency: "SEK", rate: 1, date: "today" };
  }
  const formattedDate = (date || new Date()).toISOString().split("T")[0];
  state().askedFor = formattedDate;
  const rate = state().rates[currency];
  if (rate === "throw") throw new Error("Riksbanken unavailable");
  if (rate == null) return null;
  return { currency, rate, date: formattedDate };
}
