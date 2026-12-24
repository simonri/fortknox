/**
 * Oracle for invoicing.api.07's lib/invoices/match-payment-plan.ts: planTransactionInvoiceMatch, the FX resolution
 * (resolveSekAmount, the payment-day or manual rate, paidInInvoiceCurrency) and planMatchPayment's paid / remaining /
 * status, overshoot details and named overpayment and fee accounts. Its one read is the rate, so the
 * oracle swaps `@/lib/currency/riksbanken` for invoicing_match_payment_plan_riksbanken_stand_in.ts (a
 * module.registerHooks resolve hook, installed before the module loads). Each call returns {result, rateAskedFor}.
 * Recorded by docs/port/tools/parity/record_invoicing_match_payment_plan.py.
 */

import { registerHooks } from "node:module";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";

type OracleState = {
  rates: Record<string, number | "throw" | null>;
  askedFor: string | null;
};
const state: OracleState = { rates: {}, askedFor: null };
(globalThis as Record<string, unknown>).__matchPaymentPlanOracle = state;

const RIKSBANKEN_STAND_IN = pathToFileURL(
  resolve(__dirname, "invoicing_match_payment_plan_riksbanken_stand_in.ts"),
).href;

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (
      specifier === "@/lib/currency/riksbanken" &&
      context.parentURL?.endsWith("/lib/invoices/match-payment-plan.ts")
    ) {
      return { url: RIKSBANKEN_STAND_IN, shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
});

// Loaded on first use, after the hook is in place (tsx compiles this file as CommonJS: no top-level await).
let loaded: Promise<typeof import("@/lib/invoices/match-payment-plan")> | null =
  null;
function matchPaymentPlan() {
  loaded ??= import("@/lib/invoices/match-payment-plan");
  return loaded;
}

export async function planMatch(
  rates: Record<string, number | "throw" | null>,
  transaction: Record<string, unknown>,
  invoice: Record<string, unknown>,
  opts?: Record<string, unknown>,
): Promise<unknown> {
  state.rates = rates;
  state.askedFor = null;
  const m = await matchPaymentPlan();
  const result = await m.planTransactionInvoiceMatch(
    {} as never,
    transaction as never,
    invoice as never,
    opts as never,
  );
  return { result, rateAskedFor: state.askedFor };
}
