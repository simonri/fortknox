/** Oracle for what each register projects into the liquidity forecast (reports.api.10) and the whole forecast (reports.api.11);
 * record_reports_forecast.py. */
import { registerHooks } from "node:module";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";
import {
  type ForecastRowForProjection,
  forecastRowFlows,
} from "@/lib/forecast/adapters/forecast-rows";
import {
  payableFlows,
  receivableFlows,
} from "@/lib/forecast/adapters/invoices";
import {
  type OpeningCashAccountRow,
  openingFromBankBalances,
} from "@/lib/forecast/adapters/opening";
import {
  type PaymentOrderRow,
  paymentOrderFlows,
  skattekontoPaymentsInFlight,
} from "@/lib/forecast/adapters/payment-orders";
import {
  type RecurringScheduleRow,
  recurringFlows,
} from "@/lib/forecast/adapters/recurring";
import {
  type SalaryEmployeeRow,
  type SalaryRunRow,
  salaryFlows,
} from "@/lib/forecast/adapters/salary";
import {
  type AgiMonthDue,
  fSkattDueDates,
  taxCharges,
  taxOutflows,
  type UpcomingSkattekontoRow,
  type VatPeriodDue,
} from "@/lib/forecast/adapters/tax";
import { forecastEnd } from "@/lib/forecast/calendar";
import {
  type ArrivedBankRow,
  pickRealisations,
  type RealisableForecastRow,
} from "@/lib/forecast/realise";

interface World {
  today: string;
  weeks: number;
  now: string;
  accounts: OpeningCashAccountRow[];
  receivables: Parameters<typeof receivableFlows>[0];
  payables: Parameters<typeof payableFlows>[0];
  orders: PaymentOrderRow[];
  schedules: RecurringScheduleRow[];
  vatRegistered: boolean;
  rows: ForecastRowForProjection[];
  pastOpenRows: number;
  runs: SalaryRunRow[];
  basisRun: SalaryRunRow | null;
  employees: SalaryEmployeeRow[];
  payDay: number | null;
  avgifterRate: number | null;
  synced: boolean;
  saldo: number;
  upcoming: UpcomingSkattekontoRow[];
  fSkattMonthly: number | null;
  over40m: boolean;
  firstDue: string | null;
  vat: VatPeriodDue[];
  agi: AgiMonthDue[];
}

/** Every adapter over one company, wired together as build.ts wires them. */
export function forecastAdapters(world: World) {
  const window = {
    today: world.today,
    end: forecastEnd(world.today, world.weeks),
  };
  const now = Date.parse(world.now);
  const opening = openingFromBankBalances(world.accounts, world.today);
  const queue = paymentOrderFlows(
    world.orders,
    window,
    opening.balanceTimes,
    now,
  );
  const salary = salaryFlows({
    ...world,
    covered: queue.coverage.salaryRuns,
    window,
  });
  const inFlight = skattekontoPaymentsInFlight(
    queue.skattekontoOrders,
    now,
    now,
  );
  const dueDates = fSkattDueDates(window, {
    vat_registered: world.vatRegistered,
    vat_taxable_base_over_40m: world.over40m,
    preliminary_tax_first_due_date: world.firstDue,
  });
  const charges = taxCharges({
    ...world,
    fSkattDueDates: dueDates,
    salaryBasis: salary.taxBasis,
    window,
  });
  return {
    window,
    opening: opening.opening,
    openingCaveats: opening.caveats,
    receivables: receivableFlows(world.receivables, window),
    payables: payableFlows(
      world.payables,
      queue.coverage.supplierInvoices,
      window,
    ),
    queue: {
      flows: queue.flows,
      caveats: queue.caveats,
      supplierInvoices: Object.fromEntries(queue.coverage.supplierInvoices),
      salaryRuns: Object.fromEntries(queue.coverage.salaryRuns),
    },
    inFlight,
    recurring: recurringFlows(world.schedules, world.vatRegistered, window),
    rows: forecastRowFlows(world.rows, window, world.pastOpenRows),
    salary: { ...salary, taxBasis: Object.fromEntries(salary.taxBasis) },
    dueDates,
    charges,
    taxes: taxOutflows(charges, world.saldo + inFlight, window),
  };
}

// ── the whole forecast (reports.api.11) ──────────────────────────────────────

const STAND_INS = pathToFileURL(
  resolve(__dirname, "reports_forecast_stand_ins.ts"),
).href;

type Loaded = Record<string, () => unknown>;

/** What each loader answers for the case. A source in `unread` fails. */
function loadersOf(world: World & { unread: string[] }): Loaded {
  // The longest horizon: taxCharges keeps the due dates inside the case's own.
  const window = { today: world.today, end: forecastEnd(world.today, 26) };
  const read = (source: string, answer: unknown) => () => {
    if (world.unread.includes(source)) throw new Error(`${source} down`);
    return answer;
  };
  const bank = openingFromBankBalances(world.accounts, world.today);
  const unknown = {
    amount: 0,
    source: "unknown",
    as_of: null,
    age_days: null,
    accounts: [],
  };
  return {
    loadOpening: () => ({ ...bank, opening: bank.opening ?? unknown }),
    loadPaymentOrders: read("payment_orders", world.orders),
    loadReceivablesReport: read("receivables", world.receivables),
    loadPayablesReport: read("payables", world.payables),
    loadSalaryInputs: read("salary", { ...world, caveats: [] }),
    loadTaxInputs: read("tax", {
      ...world,
      saldo: world.synced ? world.saldo : 0,
      snapshotFetchedAtMs: world.synced ? Date.parse(world.now) : null,
      fSkattDueDates: fSkattDueDates(window, {
        vat_registered: world.vatRegistered,
        vat_taxable_base_over_40m: world.over40m,
        preliminary_tax_first_due_date: world.firstDue,
      }),
      caveats: [],
    }),
    loadRecurringSchedules: read("recurring_invoices", {
      schedules: world.schedules,
      vatRegistered: world.vatRegistered,
    }),
    loadOpenForecastRows: read("forecast_rows", {
      rows: world.rows,
      pastOpenRows: world.pastOpenRows,
    }),
  };
}

// build.ts gets reports_forecast_stand_ins.ts for its adapters: their real rules, with the loaders answering from the case.
registerHooks({
  resolve(specifier, context, nextResolve) {
    return specifier.startsWith("./adapters/") &&
      context.parentURL?.includes("/lib/forecast/build")
      ? { url: STAND_INS, shortCircuit: true }
      : nextResolve(specifier, context);
  },
});

/** buildCashForecast itself over what the loaders answer, at the case's own clock. */
export async function cashForecast(world: World & { unread: string[] }) {
  (globalThis as any).__forecastLoaders = loadersOf(world);
  const clock = Date.now;
  Date.now = () => Date.parse(world.now);
  try {
    const { buildCashForecast } = await import("@/lib/forecast/build");
    return await buildCashForecast({} as never, "company-1", world);
  } finally {
    Date.now = clock;
  }
}

/** Which of the arrived bank rows realises which forecast row. */
export const realisations = (
  rows: RealisableForecastRow[],
  bankRows: ArrivedBankRow[],
  used: string[],
) => pickRealisations(rows, bankRows, new Set(used));
