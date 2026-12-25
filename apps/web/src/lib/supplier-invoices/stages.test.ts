// Port of the ladder cases of Accounted's src/lib/supplier-invoices/__tests__/stages.test.ts over the web copy of
// stages.ts (purchasing.delta.01); the open payment marker cases are in open-payment-marker.test.ts.

import { describe, expect, it } from "vitest";
import {
  countByStage,
  deriveStage,
  SUPPLIER_INVOICE_STAGES,
  stageIndex,
  stagesFor,
} from "./stages";

const base = {
  status: "registered",
  approved_at: null,
  is_credit_note: false,
  in_open_batch: false,
  reconciled: false,
};
/** A company with an attest step: faktureringsmetoden with the attest policy on. */
const attesting = {
  ...base,
  accounting_method: "accrual",
  attest_policy_on: true,
};

describe("supplier invoice stages", () => {
  it("walks the ladder from registered to reconciled", () => {
    expect(deriveStage(attesting)).toBe("registered");
    expect(deriveStage({ ...attesting, status: "overdue" })).toBe("registered");
    expect(
      deriveStage({ ...attesting, approved_at: "2026-09-06T10:00:00Z" }),
    ).toBe("approved");
    expect(deriveStage({ ...attesting, status: "approved" })).toBe("approved");
    expect(
      deriveStage({
        ...attesting,
        approved_at: "2026-09-06T10:00:00Z",
        in_open_batch: true,
      }),
    ).toBe("in_file");
    expect(
      deriveStage({
        ...attesting,
        status: "paid",
        approved_at: "2026-09-06T10:00:00Z",
      }),
    ).toBe("paid");
    expect(
      deriveStage({ ...attesting, status: "paid", reconciled: true }),
    ).toBe("reconciled");
  });

  it("takes credit notes and credited invoices off the ladder", () => {
    expect(deriveStage({ ...base, is_credit_note: true })).toBe("credited");
    expect(deriveStage({ ...base, status: "credited" })).toBe("credited");
    expect(deriveStage({ ...base, status: "reversed", approved_at: "x" })).toBe(
      "credited",
    );
    expect(stageIndex("credited")).toBe(-1);
  });

  it("a paid invoice still in an old batch reads as paid, not in file", () => {
    expect(deriveStage({ ...base, status: "paid", in_open_batch: true })).toBe(
      "paid",
    );
  });

  it("only faktureringsmetoden with the attest policy on has the attest step", () => {
    const withoutAttest = [
      "incoming",
      "registered",
      "in_file",
      "paid",
      "reconciled",
    ];
    expect(stagesFor("cash", true)).toEqual(withoutAttest);
    expect(stagesFor("cash", false)).toEqual(withoutAttest);
    expect(stagesFor("accrual", true)).toEqual([...SUPPLIER_INVOICE_STAGES]);
    expect(stagesFor(null, true)).toEqual([...SUPPLIER_INVOICE_STAGES]);
    expect(stagesFor("accrual", false)).toEqual(withoutAttest);
    expect(stagesFor("accrual", undefined)).toEqual(withoutAttest);
  });

  // #93: an attest on a kontantmetod invoice (from before a switch of method,
  // or given through the API) pointed at a step the cash ladder skips, so the
  // flow strip showed no current step.
  it("keeps an attested kontantmetod invoice on its own ladder", () => {
    const cash = { ...base, accounting_method: "cash", attest_policy_on: true };
    for (const attested of [
      { approved_at: "2026-09-06T10:00:00Z" },
      { status: "approved" },
      { status: "overdue", approved_at: "x" },
    ]) {
      const stage = deriveStage({ ...cash, ...attested });
      expect(stage).toBe("registered");
      expect(stagesFor("cash", true)).toContain(stage);
    }
    // The later steps are the same on both ladders.
    expect(
      deriveStage({ ...cash, status: "approved", in_open_batch: true }),
    ).toBe("in_file");
    expect(
      deriveStage({
        ...cash,
        status: "paid",
        approved_at: "x",
        reconciled: true,
      }),
    ).toBe("reconciled");
    // Faktureringsmetoden with the policy on, and a caller that does not say the method, still attest.
    expect(
      deriveStage({
        ...base,
        accounting_method: "accrual",
        attest_policy_on: true,
        status: "approved",
      }),
    ).toBe("approved");
    expect(
      deriveStage({
        ...base,
        accounting_method: null,
        attest_policy_on: true,
        status: "approved",
      }),
    ).toBe("approved");
  });

  // An attest given where the company has no policy on (before this rule, or
  // through the API) keeps its mark, but the ladder has no step for it.
  it("keeps an attested invoice of a company without an attest policy on its own ladder", () => {
    const noPolicy = {
      ...base,
      accounting_method: "accrual",
      attest_policy_on: false,
    };
    for (const attested of [
      { approved_at: "2026-09-06T10:00:00Z" },
      { status: "approved" },
      { status: "overdue", approved_at: "x" },
    ]) {
      const stage = deriveStage({ ...noPolicy, ...attested });
      expect(stage).toBe("registered");
      expect(stagesFor("accrual", false)).toContain(stage);
    }
    expect(deriveStage({ ...noPolicy, in_open_batch: true })).toBe("in_file");
    expect(
      deriveStage({
        ...base,
        accounting_method: "accrual",
        status: "approved",
      }),
    ).toBe("registered");
  });

  it("always answers a step on the company ladder (or credited)", () => {
    const statuses = [
      "registered",
      "approved",
      "overdue",
      "partially_paid",
      "disputed",
      "paid",
    ];
    for (const accounting_method of ["cash", "accrual"] as const) {
      for (const attest_policy_on of [true, false]) {
        for (const status of statuses) {
          for (const approved_at of [null, "2026-09-06T10:00:00Z"]) {
            for (const in_open_batch of [false, true]) {
              const stage = deriveStage({
                ...base,
                accounting_method,
                attest_policy_on,
                status,
                approved_at,
                in_open_batch,
              });
              expect(stagesFor(accounting_method, attest_policy_on)).toContain(
                stage,
              );
            }
          }
        }
      }
    }
  });

  it("counts invoices per stage", () => {
    const counts = countByStage([
      {
        stage: "registered",
        approved_at: null,
        batch: null,
        payment_order: null,
        paid: null,
        reconciled_through: null,
      },
      {
        stage: "registered",
        approved_at: null,
        batch: null,
        payment_order: null,
        paid: null,
        reconciled_through: null,
      },
      {
        stage: "paid",
        approved_at: null,
        batch: null,
        payment_order: null,
        paid: null,
        reconciled_through: null,
      },
    ]);
    expect(counts.registered).toBe(2);
    expect(counts.paid).toBe(1);
    expect(counts.reconciled).toBe(0);
  });
});
