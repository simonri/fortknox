/** Oracle for the VAT close check (reports.api.14, record_reports_vat_close_check.py): vat-close-check.ts itself, its checks, gate,
 * deadlines, comparison and settlement ageing included, over reads that answer from the case. */
import { registerHooks } from "node:module";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { parseVatPeriodArgs } from "@/lib/reports/vat-period-args";

const STAND_INS = pathToFileURL(
  resolve(__dirname, "reports_vat_close_check_stand_ins.ts"),
).href;

const READS = [
  "@/lib/bookkeeping/entry-lines",
  "@/lib/reconciliation/bank-reconciliation",
  "@/lib/reconciliation/cash-account-scope",
  "@/lib/composition/missing-underlag-errands",
  "@/lib/reports/rc-basis-gaps",
  "@/lib/reports/vat-declaration",
  "@/lib/vat/check-review-store",
  "@/lib/vat/kontantmetod-cutoff-vat-facts",
  "@/lib/reports/periodisk-sammanstallning",
  "@/lib/reports/vat-settlement-account-drift",
  "@/lib/reports/data-status",
  "@/lib/dates/iso",
  "@/lib/supabase/fetch-all",
  "@/lib/transactions/unbooked",
];

registerHooks({
  resolve(specifier, context, nextResolve) {
    return READS.includes(specifier) &&
      context.parentURL?.includes("/lib/reports/vat-close-check")
      ? { url: STAND_INS, shortCircuit: true }
      : nextResolve(specifier, context);
  },
});

/** company_settings, the count of unattested supplier invoices and verifikat_without_documents. */
function client(world: any) {
  const table = (name: string) => {
    const answer =
      name === "company_settings"
        ? { data: world.settings, error: null }
        : { count: world.unattested, error: null };
    const query: any = {
      single: async () => answer,
      maybeSingle: async () => answer,
      // biome-ignore lint/suspicious/noThenProperty: a Supabase query is awaited as it stands
      then: (done: (value: unknown) => void) => done(answer),
    };
    for (const method of ["select", "eq", "gte", "lte"])
      query[method] = () => query;
    return query;
  };
  const rpc = async (_name: string, asked: any) => ({
    data: {
      ok: true,
      total_count: world.underlagTotal,
      verifikat: world.underlag.slice(
        asked.p_offset,
        asked.p_offset + asked.p_limit,
      ),
    },
    error: null,
  });
  return { from: table, rpc } as never;
}

export async function vatCloseCheck(world: any) {
  (globalThis as any).__closeCheckWorld = world;
  const { computeVatCloseCheck, computeVatReport } = await import(
    "@/lib/reports/vat-close-check"
  );
  const { type, year, period } = world.declaration.period;
  const args = { period_type: type, year, period };
  return {
    check: await computeVatCloseCheck(args, "company-1", client(world)),
    report: await computeVatReport(args, "company-1", client(world)),
  };
}

export async function settlementDrift(
  { rows, cutover, floors }: any,
  asOf: string,
) {
  const { settlementAccountDrift } = await import(
    "@/lib/reports/vat-settlement-account-drift"
  );
  return settlementAccountDrift(rows, asOf, cutover, floors);
}

/** The voucher labels in the order both sorts of same-day verifikat give them, those comparing equal together. */
export function voucherLabelOrder(labels: string[]) {
  const compare = (a: string, b: string) =>
    a.localeCompare(b, "sv", { numeric: true });
  const groups: string[][] = [];
  for (const label of [...labels].sort(compare)) {
    const last = groups.at(-1);
    if (last && compare(last[0]!, label) === 0) last.push(label);
    else groups.push([label]);
  }
  return groups;
}

export function periodArgs(args: Record<string, unknown>) {
  try {
    return { asked: Object.values(parseVatPeriodArgs(args)) };
  } catch (error) {
    return { refused: (error as Error).message };
  }
}
