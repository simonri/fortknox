/**
 * Oracle for invoicing.api.02's early port of lib/invoices/self-billed-sale.ts: resolveSelfBilledSaleDraft, the draft
 * a received self-billing invoice is costed into (per-line roundOre VAT, the double-summed subtotal, the total, the
 * mixed-rate vat_rate, convertToSEK of subtotal / VAT / total). Its reads are the customer row and the invoice-date
 * rate, so the oracle hands it a one-row Supabase double and swaps `@/lib/currency/riksbanken` for
 * invoicing_self_billed_riksbanken_stand_in.ts (a module.registerHooks resolve hook, installed before the module
 * loads). Each call returns {result, rateAskedFor}: the TS result as it is and the Date the rate was asked for.
 * Recorded by docs/port/tools/parity/record_invoicing_self_billed.py.
 */

import { registerHooks } from "node:module";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";

type OracleState = {
  rate: { rate: number; date: string } | null;
  askedFor: string | null;
};
const state: OracleState = { rate: null, askedFor: null };
(globalThis as Record<string, unknown>).__selfBilledOracle = state;

const RIKSBANKEN_STAND_IN = pathToFileURL(
  resolve(__dirname, "invoicing_self_billed_riksbanken_stand_in.ts"),
).href;

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (
      specifier === "@/lib/currency/riksbanken" &&
      context.parentURL?.endsWith("/lib/invoices/self-billed-sale.ts")
    ) {
      return { url: RIKSBANKEN_STAND_IN, shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
});

// Loaded on first use, after the hook is in place (tsx compiles this file as CommonJS: no top-level await).
let loaded: Promise<typeof import("@/lib/invoices/self-billed-sale")> | null =
  null;
function selfBilled() {
  loaded ??= import("@/lib/invoices/self-billed-sale");
  return loaded;
}

function customerOnly(customer: Record<string, unknown> | null) {
  const chain = {
    select: () => chain,
    eq: () => chain,
    maybeSingle: async () => ({ data: customer, error: null }),
  };
  return { from: () => chain };
}

export async function resolveDraft(
  customer: Record<string, unknown> | null,
  rate: { rate: number; date: string } | null,
  input: Record<string, unknown>,
): Promise<unknown> {
  state.rate = rate;
  state.askedFor = null;
  const m = await selfBilled();
  const result = await m.resolveSelfBilledSaleDraft(
    // biome-ignore lint/suspicious/noExplicitAny: a one-row Supabase double
    customerOnly(customer) as any,
    "company",
    // biome-ignore lint/suspicious/noExplicitAny: the recorded input
    input as any,
  );
  return { result, rateAskedFor: state.askedFor };
}
