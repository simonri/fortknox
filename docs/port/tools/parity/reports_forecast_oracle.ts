/** Oracle for what each register projects into the liquidity forecast (reports.api.10, record_reports_forecast.py). */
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
