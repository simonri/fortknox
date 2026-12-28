/** The reads vat-close-check.ts makes, answering from the case reports_vat_close_check_oracle.ts put in globalThis. What a case names in
 * `unread` fails. */
import { settlementAccountDrift } from "@/lib/reports/vat-settlement-account-drift";
import { vatCheckFingerprint } from "@/lib/vat/check-reviews";

export { DEFAULT_SETTLEMENT_ACCOUNT } from "@/lib/reconciliation/cash-account-scope";
export {
  rcInputTotalsFromDeclaration,
  VAT_SETTLEMENT_NET_ACCOUNTS,
} from "@/lib/reports/vat-declaration";

const world = () => (globalThis as any).__closeCheckWorld;

function read<T>(source: string, answer: T): T {
  if (world().unread.includes(source)) throw new Error(`${source} down`);
  return answer;
}

export const computeVatDeclaration = async (
  _client: unknown,
  _company: string,
  _type: string,
  year: number,
  period: number,
) => {
  const asked = world().declaration.period;
  const current = asked.year === year && asked.period === period;
  return current
    ? {
        declaration: world().declaration,
        periodSource: world().periodSource,
        settlementShapedEntries: world().shaped,
      }
    : {
        declaration: {
          ...world().declaration,
          rutor: read("previous", world().previousRutor),
        },
        periodSource: "calendar",
        settlementShapedEntries: [],
      };
};
export const fetchAllRows = async () => world().tagged;
export const fetchLinesByEntryIds = async (_client: unknown, ids: string[]) =>
  world()
    .onNetAccount.filter((id: string) => ids.includes(id))
    .map((id: string) => ({ id: `line-${id}`, journal_entry_id: id }));
export const findRcBasisGaps = async () => read("gaps", world().gaps);
export const fetchKontantmetodCutoffVatFacts = async () =>
  world().cutoff ?? undefined;
/** A review of each finding the case names, on the figures it has now. */
export const listVatCheckReviews = async () => {
  const { vatFilingVerdict } = await import("@/lib/reports/vat-close-check");
  const { declaration, gaps, cutoff, reviewed } = world();
  const { checks } = await vatFilingVerdict(
    {} as never,
    "company-1",
    declaration,
    { kontantmetodCutoff: cutoff ?? undefined },
  );
  return read(
    "reviews",
    checks
      .filter((check) => reviewed.includes(check.code))
      .map((check) => ({
        check_code: check.code,
        fingerprint: vatCheckFingerprint(check, { declaration, gaps }),
        reviewed_at: "2026-10-01T08:00:00.000Z",
        reviewed_by: "user-1",
        reviewed_by_label: "Anna",
        note: null,
        source: "web",
      })),
  );
};
export const resolveCashAccountScope = async () => world().scope;
export const getReconciliationStatus = async () => world().reconciliation;
export const countUnbookedBankTransactions = async () => ({
  total: world().unbooked,
});
export const findUnattributedEuSales = async () => read("sales", world().sales);
export const MISSING_UNDERLAG_ERRANDS = {
  module: "inbox",
  maxRows: 250,
  kinds: async () => read("errands", new Map(Object.entries(world().errands))),
};
export const computeSettlementAccountDrift = async (
  _client: unknown,
  _company: string,
  asOf: string,
) => {
  const { rows, cutover, floors } = world().settlement;
  return read("drift", settlementAccountDrift(rows, asOf, cutover, floors));
};
export const todayIsoStockholm = () => world().today;
export const buildRangeDataStatus = async () => null;
