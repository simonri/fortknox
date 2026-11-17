/**
 * Oracle for bookkeeping.api.01's early ports: buildOpeningBalanceLines of lib/core/bookkeeping/opening-balance-split.ts
 * takes its object balances as a Map, which a JSON fixture cannot carry, so this wrapper builds the Map from
 * [accountNumber, parts] entries in fixture order. distributeOre and getRevenueAccount are recorded straight from
 * their modules. Recorded by docs/port/tools/parity/record_bookkeeping_api01.py.
 */

import type { ObjectBalanceSplit } from "@/lib/bookkeeping/dimension-carry";
import { buildOpeningBalanceLines } from "@/lib/core/bookkeeping/opening-balance-split";

export function openingBalanceLines(
  accounts: Array<{
    account_number: string;
    account_name: string;
    net: number;
  }>,
  objects: Array<[string, ObjectBalanceSplit[]]>,
): unknown {
  return buildOpeningBalanceLines(accounts, new Map(objects));
}
