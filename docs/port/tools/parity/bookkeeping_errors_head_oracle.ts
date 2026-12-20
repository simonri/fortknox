/**
 * Oracle for lib/bookkeeping/errors.ts at f55bc8614 (bookkeeping.delta.20): what the Python port of each typed error
 * class must reproduce beyond the code/keys pin of bookkeeping_errors_oracle.ts. Recorded by
 * record_bookkeeping_errors.py into tests/parity/bookkeeping/errors_*.expected.json.gz.
 */

import * as errors from "@/lib/bookkeeping/errors";

type Ctor = new (...a: unknown[]) => Error;

/** One instance of `className` built from `args`: its name, code, message and own fields (Object.entries). */
export function errorInstance(className: string, args: unknown[]): unknown {
  const Cls = (errors as unknown as Record<string, Ctor>)[className];
  const err = new Cls(...args);
  return {
    name: err.name,
    message: err.message,
    fields: Object.fromEntries(Object.entries(err)),
    isBookkeepingError: errors.isBookkeepingError(err),
  };
}

/** bookkeepingErrorResponse for one instance: its status and JSON body, or null. */
export async function errorResponse(
  className: string,
  args: unknown[],
): Promise<unknown> {
  const Cls = (errors as unknown as Record<string, Ctor>)[className];
  const res = errors.bookkeepingErrorResponse(new Cls(...args));
  return res ? { status: res.status, body: await res.json() } : null;
}

export function valueAdjustmentBlockFromRpc(message: string): unknown {
  return errors.valueAdjustmentBlockFromRpc(message);
}

export function k3TransitionBlockFromRpc(message: string): unknown {
  return errors.k3TransitionBlockFromRpc(message);
}

export function contractRevenueRefusalFromRpc(message: string): unknown {
  return errors.contractRevenueRefusalFromRpc(message);
}

/** sieSourceVoucherTaken: null, or the error's fields and message. */
export function sieSourceVoucherTaken(error: {
  code?: string;
  message: string;
  details?: string | null;
}): unknown {
  const err = errors.sieSourceVoucherTaken(error);
  return err
    ? { message: err.message, fields: Object.fromEntries(Object.entries(err)) }
    : null;
}

export function isBankBookingContextRefusal(
  pgCode: unknown,
  message: unknown,
): unknown {
  return errors.isBankBookingContextRefusal(pgCode, message);
}
