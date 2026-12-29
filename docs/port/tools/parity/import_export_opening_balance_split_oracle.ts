/**
 * An opening balance split per project, for the Python port (import_export.api.08): the plan per account, the rättelser
 * that book it, what it moves and its fingerprint. record_import_export_opening_balance_split.py records it.
 */

import type { ObjectBalanceSplit } from "@/lib/bookkeeping/dimension-carry";
import {
  type CurrentIbLine,
  changedAmount,
  planOpeningBalanceSplit,
  planRattelseCalls,
  splitFingerprint,
} from "@/lib/import/opening-balance/split-per-project";

export function split(
  currentLines: CurrentIbLine[],
  objectBalances: [string, ObjectBalanceSplit[]][],
  accumulating: string[] | null,
  documented: string[],
  max: number,
): unknown {
  const accounts = planOpeningBalanceSplit({
    currentLines,
    objectBalances: new Map(objectBalances),
    accountNames: new Map([["1470", "Pågående arbeten"]]),
    lineIdsWithDocuments: new Set(documented),
    accumulatingDimensions: accumulating ? new Set(accumulating) : undefined,
  });
  return JSON.parse(
    JSON.stringify({
      accounts,
      calls: planRattelseCalls(accounts, max),
      changed: changedAmount(accounts),
      fingerprint: splitFingerprint("ib-1", accounts),
    }),
  );
}
