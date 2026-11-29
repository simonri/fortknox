/**
 * The salary payment-file generators read the clock (pain.001's CreDtTm, the LB TK11 write date), so a plain
 * recording would hold the instant it was recorded at. These wrappers run them with the clock frozen at `nowIso`, as
 * company_oracle.ts does: a no-argument `new Date()` and `Date.now()` answer the frozen instant, every other
 * construction passes through. A generator that throws is recorded as the throw (run.mjs).
 * Python: api.salary.payment.{pain001_generator,bg_lb_generator} with `now` / `today` given the same instant.
 */

import {
  generateBankgiroPaymentBgLb,
  generateBgLb,
} from "@/lib/salary/payment/bg-lb-generator";
import { generatePain001 } from "@/lib/salary/payment/pain001-generator";

function frozenAt<T>(nowIso: string, run: () => T): T {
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
    return run();
  } finally {
    globalThis.Date = RealDate;
  }
}

export function pain001At(
  nowIso: string,
  ...args: Parameters<typeof generatePain001>
): string {
  return frozenAt(nowIso, () => generatePain001(...args));
}

export function bgLbAt(
  nowIso: string,
  ...args: Parameters<typeof generateBgLb>
): ReturnType<typeof generateBgLb> {
  return frozenAt(nowIso, () => generateBgLb(...args));
}

export function bankgiroPaymentBgLbAt(
  nowIso: string,
  ...args: Parameters<typeof generateBankgiroPaymentBgLb>
): ReturnType<typeof generateBankgiroPaymentBgLb> {
  return frozenAt(nowIso, () => generateBankgiroPaymentBgLb(...args));
}
