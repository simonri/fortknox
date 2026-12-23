/**
 * Oracle for bookkeeping.api.06's early port of lib/bookkeeping/rot-rut-entries.ts: createRotRutPayoutSetEntry,
 * createRotRutPayoutEntry, createRotRutReclaimEntry and createMigratedDeductionEntry. Their only side effects are the
 * two engine calls (through lib/posting/port with POSTING_EVENTS off) and the primary bank account lookup, so the
 * oracle swaps the engine and settlement-account for bookkeeping_rot_rut_engine_stand_in.ts (a module.registerHooks
 * resolve hook, installed before rot-rut-entries.ts is loaded) the way the Accounted tests vi.mock them:
 *   findFiscalPeriod  answers the case's `fiscalPeriodId` (null = no open period) and records the date it was asked;
 *   createJournalEntry returns the CreateJournalEntryInput it was given.
 * Each call returns {periodDate, input}, or the throw (message) when the builder refuses.
 * Recorded by docs/port/tools/parity/record_bookkeeping_rot_rut_entries.py.
 */

import { registerHooks } from "node:module";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";

type Capture = { fiscalPeriodId: string | null; periodDate: string | null };
const state: Capture = { fiscalPeriodId: null, periodDate: null };
(globalThis as Record<string, unknown>).__rotRutOracle = state;

const ENGINE_STAND_IN = pathToFileURL(
  resolve(__dirname, "bookkeeping_rot_rut_engine_stand_in.ts"),
).href;

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (
      /(^\.|\/bookkeeping)\/(engine|settlement-account)$/.test(specifier) &&
      /\/lib\/(bookkeeping\/rot-rut-entries|posting\/port)\.ts$/.test(
        context.parentURL ?? "",
      )
    ) {
      return { url: ENGINE_STAND_IN, shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
});

// Loaded on first use, after the hook is in place (tsx compiles this file as CommonJS: no top-level await).
let loaded: Promise<typeof import("@/lib/bookkeeping/rot-rut-entries")> | null =
  null;
function entries() {
  loaded ??= import("@/lib/bookkeeping/rot-rut-entries");
  return loaded;
}

async function run(
  fiscalPeriodId: string | null,
  call: (m: Awaited<ReturnType<typeof entries>>) => Promise<unknown>,
): Promise<unknown> {
  state.fiscalPeriodId = fiscalPeriodId;
  state.periodDate = null;
  const input = await call(await entries());
  return { periodDate: state.periodDate, input };
}

export function payoutSet(
  fiscalPeriodId: string | null,
  params: never,
): Promise<unknown> {
  return run(fiscalPeriodId, (m) =>
    m.createRotRutPayoutSetEntry({} as never, "company-1", "user-1", params),
  );
}

export function payout(
  fiscalPeriodId: string | null,
  params: never,
): Promise<unknown> {
  return run(fiscalPeriodId, (m) =>
    m.createRotRutPayoutEntry({} as never, "company-1", "user-1", params),
  );
}

export function reclaim(
  fiscalPeriodId: string | null,
  params: never,
): Promise<unknown> {
  return run(fiscalPeriodId, (m) =>
    m.createRotRutReclaimEntry({} as never, "company-1", "user-1", params),
  );
}

export function migratedDeduction(
  fiscalPeriodId: string | null,
  params: never,
): Promise<unknown> {
  return run(fiscalPeriodId, (m) =>
    m.createMigratedDeductionEntry({} as never, "company-1", "user-1", params),
  );
}
