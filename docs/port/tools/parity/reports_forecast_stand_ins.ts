/**
 * The adapters reports_forecast_oracle.ts hands lib/forecast/build: their own rules, and loaders that answer from the case the oracle put
 * in globalThis.
 */
export { forecastRowFlows } from "@/lib/forecast/adapters/forecast-rows";
export {
  payableFlows,
  receivableFlows,
} from "@/lib/forecast/adapters/invoices";
export {
  paymentOrderFlows,
  skattekontoPaymentsInFlight,
} from "@/lib/forecast/adapters/payment-orders";
export { recurringFlows } from "@/lib/forecast/adapters/recurring";
export { salaryFlows } from "@/lib/forecast/adapters/salary";
export { taxCharges, taxOutflows } from "@/lib/forecast/adapters/tax";

const answer = (loader: string) => async () =>
  (globalThis as any).__forecastLoaders[loader]();

export const loadOpening = answer("loadOpening");
export const loadPaymentOrders = answer("loadPaymentOrders");
export const loadReceivablesReport = answer("loadReceivablesReport");
export const loadPayablesReport = answer("loadPayablesReport");
export const loadSalaryInputs = answer("loadSalaryInputs");
export const loadTaxInputs = answer("loadTaxInputs");
export const loadRecurringSchedules = answer("loadRecurringSchedules");
export const loadOpenForecastRows = answer("loadOpenForecastRows");
