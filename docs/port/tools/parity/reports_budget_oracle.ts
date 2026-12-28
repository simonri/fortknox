/** Oracle for a budget's spread over the months and its copy of last year's actuals (reports.api.10, record_reports_budget.py). */
import {
  type AccountMonthAmount,
  copyActualsToMonths,
} from "@/lib/budgets/copy";
import {
  type MonthAmount,
  profileFromActuals,
  spreadByProfile,
  spreadEvenly,
} from "@/lib/budgets/spread";

/** Both spreads of one yearly amount: evenly, and by the season of one account's actuals. */
export function budgetSpread(
  total: number,
  months: string[],
  actuals: MonthAmount[],
) {
  const season = spreadByProfile(total, months, profileFromActuals(actuals));
  return {
    even: spreadEvenly(total, months),
    season: season.months,
    fellBack: season.fellBackToEven,
  };
}

/** The cells of a copy; an unscaled 0 of a scaled negative is 0. */
export function budgetCopy(
  actuals: AccountMonthAmount[],
  months: string[],
  percentChange: number,
) {
  return copyActualsToMonths(actuals, months, percentChange).map((c) => ({
    ...c,
    amount: c.amount + 0,
  }));
}
