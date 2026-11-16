/**
 * src/lib/company/compute-fiscal-period.ts reads the clock (`new Date().getFullYear()`) for its standard branch, so a
 * plain recording would hold the year it was recorded in. This wrapper runs it with the clock frozen at `nowIso`, the
 * way the Accounted tests do with vi.setSystemTime: a no-argument `new Date()` and `Date.now()` answer the frozen
 * instant, every other construction (`new Date(endYear, endMonth, 0)`) passes through untouched.
 * Python: `company_helpers._today` frozen to the same date.
 */
import { computeFiscalPeriod } from "@/lib/company/compute-fiscal-period";

export function computeFiscalPeriodAt(
  nowIso: string,
  s: Parameters<typeof computeFiscalPeriod>[0],
): ReturnType<typeof computeFiscalPeriod> {
  const RealDate = globalThis.Date;
  const frozen = new RealDate(nowIso).getTime();
  class FrozenDate extends RealDate {
    constructor(...args: unknown[]) {
      if (args.length === 0) super(frozen);
      else super(...(args as [string]));
    }
    static now(): number {
      return frozen;
    }
  }
  globalThis.Date = FrozenDate as DateConstructor;
  try {
    return computeFiscalPeriod(s);
  } finally {
    globalThis.Date = RealDate;
  }
}
