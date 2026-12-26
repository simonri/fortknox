/**
 * generateSkattekontoOcr reads the clock: a ten-digit personnummer gets its century from today's date in Stockholm. This
 * wrapper runs it with the clock frozen at `nowIso` and answers a refusal as its code and message.
 * Python: `today_iso_stockholm` of `api.customers.personal_number_shape` answered at the same instant.
 */
import { FilingIdentityError } from "@/lib/invariants/org-number";
import { generateSkattekontoOcr } from "@/lib/skatteverket/skattekonto-ocr";

type Args = Parameters<typeof generateSkattekontoOcr>;

export function generateSkattekontoOcrAt(
  nowIso: string,
  orgOrPersonnummer: Args[0],
  entityType: Args[1],
): { ocr: string } | { refused: string; message: string } {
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
    return { ocr: generateSkattekontoOcr(orgOrPersonnummer, entityType) };
  } catch (error) {
    if (!(error instanceof FilingIdentityError)) throw error;
    return { refused: error.code, message: error.message };
  } finally {
    globalThis.Date = RealDate;
  }
}
