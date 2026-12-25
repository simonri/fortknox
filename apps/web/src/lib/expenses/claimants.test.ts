// The cases Accounted's payer.test.ts and expense-payout-candidates.test.ts gained at f55bc8614, against the web copies
// (purchasing.delta.01); the Python ports are purchasing.delta.08's.
import { describe, expect, it } from "vitest";
import { outstandingByClaimant } from "@/lib/expenses/expense-payout-candidates";
import { lastOwnerClaimantName } from "@/lib/expenses/payer";

describe('lastOwnerClaimantName (PH 101: "Jag, privat" remembers the name)', () => {
  const owner = (claimant_name: string | null, created_at: string | null) => ({
    employee_id: null,
    claimant_name,
    created_at,
  });

  it("is the name the most recently registered owner claim was typed under, trimmed", () => {
    expect(
      lastOwnerClaimantName([
        owner("Anna", "2026-10-01T10:00:00+00:00"),
        owner("  Kim  ", "2026-10-21T21:56:14.096565+00:00"),
        owner("Anna", "2026-10-20T08:00:00+00:00"),
      ]),
    ).toBe("Kim");
  });

  it("skips an employee's claim: the name belongs to the employee row", () => {
    expect(
      lastOwnerClaimantName([
        owner("Kim", "2026-10-01T10:00:00+00:00"),
        {
          employee_id: "emp-1",
          claimant_name: "Sam Anställd",
          created_at: "2026-10-22T10:00:00+00:00",
        },
      ]),
    ).toBe("Kim");
  });

  it('skips a claim left on the fallback label, so the typed name wins over "Ägare"', () => {
    expect(
      lastOwnerClaimantName([
        owner("Kim", "2026-10-21T21:47:06+00:00"),
        owner("Ägare", "2026-10-21T21:53:53+00:00"),
        owner("medlem", "2026-10-21T21:54:00+00:00"),
        owner("Owner", "2026-10-21T21:55:00+00:00"),
      ]),
    ).toBe("Kim");
  });

  it("is null without a typed owner name, so the field stays empty with the fallback as placeholder", () => {
    expect(lastOwnerClaimantName([])).toBeNull();
    expect(
      lastOwnerClaimantName([
        owner("Ägare", "2026-10-21T21:53:53+00:00"),
        owner("   ", null),
        owner(null, null),
      ]),
    ).toBeNull();
  });

  it("still answers when a row has no readable date", () => {
    expect(lastOwnerClaimantName([owner("Kim", null)])).toBe("Kim");
    expect(
      lastOwnerClaimantName([
        owner("Kim", "not a date"),
        owner("Anna", "2026-10-01T10:00:00+00:00"),
      ]),
    ).toBe("Anna");
  });
});

describe("outstandingByClaimant", () => {
  // An owner who typed their name in two cases on the Utlägg page and left
  // it empty once: two people to pay, not three, as the payout RPC sees it.
  const claim = (
    claimant_name: string,
    amount_sek: number,
    awaits_payout = true,
  ) => ({
    employee_id: null,
    claimant_name,
    amount_sek,
    awaits_payout,
  });

  it('sums "Kim" and "kim" as one person, keyed like the payout RPC', () => {
    const out = outstandingByClaimant([
      claim("Kim", 400),
      claim("Kim", 271.43),
      claim("kim", 1232),
      claim("Ägare", 900),
      claim("Kim", 5000, false),
    ]);
    expect(out).toEqual([
      { key: "owner:kim", claimant_name: "Kim", total_sek: 1903.43 },
      { key: "owner:ägare", claimant_name: "Ägare", total_sek: 900 },
    ]);
  });

  it("keeps an employee apart from an owner with the same name", () => {
    const out = outstandingByClaimant([
      claim("Anna Berg", 100),
      {
        employee_id: "emp-1",
        claimant_name: "Anna Berg",
        amount_sek: "50",
        awaits_payout: true,
      },
    ]);
    expect(out.map((p) => p.key)).toEqual(["owner:anna berg", "emp-1"]);
  });
});
