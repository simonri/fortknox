/**
 * Oracle for invoicing.api.04's lib/invoices/build-invoice-write.ts: buildInvoiceWriteData, the computed invoice row
 * (subtotal / per-line VAT / total, the SEK twins through convertToSEK, the mixed-rate vat_rate, the header treatment,
 * ROT/RUT deduction totals, the quote and delivery-note shapes) and the item rows, or the same refusal. Its reads are
 * company_settings, the chart_of_accounts override check and the articles ownership check, so the oracle hands it a
 * Supabase double over the case's rows, and swaps `@/lib/currency/riksbanken` for
 * invoicing_self_billed_riksbanken_stand_in.ts (a module.registerHooks resolve hook, installed before the module
 * loads). A freshly encrypted personnummer (random IV) is recorded as `ENC(<plaintext>)`. Each call returns
 * {result, rateAskedFor}. Recorded by docs/port/tools/parity/record_invoicing_build_invoice_write.py.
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
      context.parentURL?.endsWith("/lib/invoices/build-invoice-write.ts")
    ) {
      return { url: RIKSBANKEN_STAND_IN, shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
});

let loaded: Promise<
  [
    typeof import("@/lib/invoices/build-invoice-write"),
    typeof import("@/lib/salary/personnummer"),
  ]
> | null = null;
function modules() {
  loaded ??= Promise.all([
    import("@/lib/invoices/build-invoice-write"),
    import("@/lib/salary/personnummer"),
  ]);
  return loaded;
}

type World = {
  settings: Record<string, unknown> | null;
  accounts: string[];
  articles: string[];
};

function supabaseDouble(world: World) {
  return {
    from(table: string) {
      let inList: string[] = [];
      const rows = () => {
        if (table === "chart_of_accounts") {
          return inList
            .filter((a) => world.accounts.includes(a))
            .map((account_number) => ({ account_number }));
        }
        if (table === "articles") {
          return inList
            .filter((a) => world.articles.includes(a))
            .map((id) => ({ id }));
        }
        return [];
      };
      const chain: Record<string, unknown> = {
        select: () => chain,
        eq: () => chain,
        gte: () => chain,
        lte: () => chain,
        in: (_column: string, values: string[]) => {
          inList = values;
          return chain;
        },
        maybeSingle: async () => ({ data: world.settings, error: null }),
        // biome-ignore lint/suspicious/noThenProperty: PostgREST builders are thenables; the double has to be one too
        then: (ok: (v: unknown) => unknown, fail?: (e: unknown) => unknown) =>
          Promise.resolve({ data: rows(), error: null }).then(ok, fail),
      };
      return chain;
    },
  };
}

export async function build(
  world: World,
  rate: { rate: number; date: string } | null,
  params: {
    customer: Record<string, unknown>;
    documentType: string;
    input: Record<string, unknown>;
    existingPersonnummer?: { encrypted: string; last4: string | null } | null;
    existingVatOverride?: Record<string, unknown> | null;
  },
): Promise<unknown> {
  state.rate = rate;
  state.askedFor = null;
  const [m, pn] = await modules();
  const result = (await m.buildInvoiceWriteData({
    supabase: supabaseDouble(world) as any,
    companyId: "company",
    customer: params.customer as any,
    documentType: params.documentType as any,
    input: params.input as any,
    existingPersonnummer: params.existingPersonnummer,
    existingVatOverride: params.existingVatOverride as any,
  })) as any;
  const fields = result.ok ? result.invoiceFields : null;
  if (
    fields?.deduction_personnummer_encrypted &&
    fields.deduction_personnummer_encrypted !==
      params.existingPersonnummer?.encrypted
  ) {
    fields.deduction_personnummer_encrypted = `ENC(${pn.decryptPersonnummer(fields.deduction_personnummer_encrypted)})`;
  }
  return { result, rateAskedFor: state.askedFor };
}
