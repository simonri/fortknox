import type { DateRangeValue } from "@/components/common/ReportDateRange";
import type { DimensionFilterValue } from "@/components/reports/DimensionFilter";
import type { AccountDrilldown } from "@/components/reports/drilldown-click";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stubs of the report views FocusedReport (reports.web.03) opens and later chunks of this module port: each keeps its
 * props and renders nothing, so its report shows the shell alone. The owning chunk writes the view at its own path
 * (lazy-views/<name>.tsx, or beside this file), points FocusedReport's import at it and deletes the stub here. Rows:
 * docs/port/manifest/stubs/reports.csv.
 */
function stub(source: string): null {
  markPortStub(`src/components/reports/${source}`);
  return null;
}

type Period = { periodId: string };
type Ranged = Period & { dateRange: DateRangeValue };
type Drilled = Ranged & { drilldown: AccountDrilldown };

// reports.web.03 part 2
export const NEDeclarationView = (_props: Period) =>
  stub("NEDeclarationView.tsx:NEDeclarationView");
export const PeriodiskSammanstallningView = () =>
  stub("PeriodiskSammanstallningView.tsx:PeriodiskSammanstallningView");
export const SemesterskuldView = (_props: Period) =>
  stub("SemesterskuldView.tsx:SemesterskuldView");

// reports.web.04
export const TrialBalanceView = (_props: Drilled) =>
  stub("lazy-views/TrialBalanceView.tsx:default");
export const IncomeStatementView = (
  _props: Drilled & { dimensionFilter?: DimensionFilterValue | null },
) => stub("lazy-views/IncomeStatementView.tsx:default");
export const BalanceSheetView = (_props: Drilled) =>
  stub("lazy-views/BalanceSheetView.tsx:default");
export const ResultatrapportView = (
  _props: Drilled & {
    dimensionFilter?: DimensionFilterValue | null;
    budgetId?: string | null;
  },
) => stub("lazy-views/ResultatrapportView.tsx:default");
export const BalansrapportView = (_props: Drilled) =>
  stub("lazy-views/BalansrapportView.tsx:default");
export const VatDeclarationView = (_props: { pageTitle?: string }) =>
  stub("lazy-views/VatDeclarationView.tsx:default");
export const SupplierLedgerView = (_props: Period) =>
  stub("lazy-views/SupplierLedgerView.tsx:default");
export const GeneralLedgerView = (
  _props: Period & {
    initialAccountFilter: string | null;
    dimensionFilter?: DimensionFilterValue | null;
    dateRange?: DateRangeValue;
  },
) => stub("lazy-views/GeneralLedgerView.tsx:default");
export const JournalRegisterView = (_props: Period) =>
  stub("lazy-views/JournalRegisterView.tsx:default");
export const ARLedgerView = (_props: Period) =>
  stub("lazy-views/ARLedgerView.tsx:default");
export const DimensionPnlView = (
  _props: Ranged & { budgetId?: string | null },
) => stub("lazy-views/DimensionPnlView.tsx:default");
export const SystemdokumentationView = (_props: Period) =>
  stub("SystemdokumentationView.tsx:SystemdokumentationView");

// reports.web.07
export const INK3UnderlagView = (_props: Period) =>
  stub("INK3UnderlagView.tsx:INK3UnderlagView");

// reports.web.08
export const DimensionCrossView = (_props: Ranged) =>
  stub("lazy-views/DimensionCrossView.tsx:default");
export const OssUnderlagView = () =>
  stub("OssUnderlagView.tsx:OssUnderlagView");
