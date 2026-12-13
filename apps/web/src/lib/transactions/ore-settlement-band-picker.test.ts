import { describe, expect, it } from "vitest";
import { ownerAtPin } from "@/routes/_app/-source-pins";

/**
 * The picker door of src/lib/bookkeeping/__tests__/ore-settlement-band.test.ts
 * (the invoices ticked in the picker, planPickedAllocations): öresavrundning is
 * a gap strictly under one krona. split-match.ts is browser-only in Fortknox;
 * the other doors of that test are services/api's test_ore_settlement_band.py.
 * planPickedAllocations arrives with split-match.ts at f55bc8614
 * (banking.delta.19), so the suite waits on that chunk.
 */
const INSIDE: ReadonlyArray<[owed: number, bank: number]> = [
  [100, 99.01],
  [100, 100.99],
  [100, 100.5],
  [533.75, 534],
];
const OUTSIDE: ReadonlyArray<[owed: number, bank: number]> = [
  [100, 99],
  [100, 98.99],
];

type PickedInvoice = {
  id: string;
  kind: "customer_invoice";
  remaining: number;
  dueDate: string | null;
};
type PlanPickedAllocations = (
  rowAmount: number,
  picked: readonly PickedInvoice[],
) => { outcome: string };

async function planPickedAllocations(
  rowAmount: number,
  picked: readonly PickedInvoice[],
) {
  const splitMatch = (await import("./split-match")) as unknown as {
    planPickedAllocations: PlanPickedAllocations;
  };
  return splitMatch.planPickedAllocations(rowAmount, picked);
}

const ticked = (owed: number): PickedInvoice[] => [
  { id: "i", kind: "customer_invoice", remaining: owed, dueDate: null },
];

describe.skipIf(!ownerAtPin("banking.delta.19"))(
  "öresavrundning in the picker",
  () => {
    it.each(INSIDE)(
      "owed %d, bank %d: the invoices ticked in the picker settle on 3740",
      async (owed, bank) => {
        expect((await planPickedAllocations(bank, ticked(owed))).outcome).toBe(
          "ore_rounding",
        );
      },
    );

    it.each(OUTSIDE)(
      "owed %d, bank %d: a krona or more short is no öresavrundning",
      async (owed, bank) => {
        expect(
          (await planPickedAllocations(bank, ticked(owed))).outcome,
        ).not.toBe("ore_rounding");
      },
    );
  },
);
