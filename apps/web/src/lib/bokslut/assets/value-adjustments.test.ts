/**
 * Pins the owner-value copy of Accounted's src/lib/bokslut/assets/value-adjustments.ts (closing) to the TS: the
 * register reads the asset dialogs use. Accounted's own value-adjustments.test.ts drives the closing service and moves
 * with closing's port; these cases follow the TS functions as written.
 */
import { describe, expect, it } from "vitest";
import type { AssetValueAdjustment } from "@/types";
import {
  effectiveAdjustments,
  netWrittenDown,
  writtenDownByAccount,
  writtenDownByKey,
} from "./value-adjustments";

function row(
  patch: Partial<AssetValueAdjustment> &
    Pick<AssetValueAdjustment, "kind" | "amount" | "adjustment_date">,
): AssetValueAdjustment {
  return {
    id: `va-${patch.adjustment_date}-${patch.kind}`,
    asset_id: "asset-1",
    component_id: null,
    fiscal_period_id: "fp-1",
    recoverable_amount: null,
    reason: "test",
    expense_account: "7720",
    accumulated_account: "1229",
    journal_entry_id: "je-1",
    created_at: "2026-01-01T00:00:00Z",
    ...patch,
  };
}

const asset = {
  id: "asset-1",
  value_adjustments: [
    row({
      kind: "impairment",
      amount: "1000.004",
      adjustment_date: "2025-12-31",
    }),
    row({
      kind: "impairment_reversal",
      amount: 300,
      adjustment_date: "2026-12-31",
      journal_entry: { status: "posted" },
    }),
    row({
      kind: "impairment",
      amount: 500,
      adjustment_date: "2026-12-31",
      journal_entry: { status: "draft" },
    }),
    row({
      kind: "impairment",
      amount: 200,
      adjustment_date: "2026-12-31",
      component_id: "cmp-1",
      accumulated_account: "1119",
    }),
  ],
};

describe("value adjustments", () => {
  it("counts only posted vouchers, a row without its voucher embedded as posted", () => {
    expect(effectiveAdjustments(asset)).toHaveLength(3);
    expect(effectiveAdjustments({})).toEqual([]);
  });

  it("nets write-downs less reversals per register key, rounded to the öre", () => {
    const byKey = writtenDownByKey(asset);
    expect(byKey.get("asset-1")).toBe(700);
    expect(byKey.get("cmp-1")).toBe(200);
    expect(
      writtenDownByKey(asset, { before: "2026-12-31" }).get("asset-1"),
    ).toBe(1000);
  });

  it("totals the whole net write-down, optionally through a day", () => {
    expect(netWrittenDown(asset)).toBe(900);
    expect(netWrittenDown(asset, "2026-06-30")).toBe(1000);
    expect(netWrittenDown({ id: "x" })).toBe(0);
  });

  it("splits the outstanding write-down per accumulated account", () => {
    const byAccount = writtenDownByAccount(asset);
    expect(byAccount.get("1229")).toBe(700);
    expect(byAccount.get("1119")).toBe(200);
  });
});
