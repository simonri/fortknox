import { hashKey } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";
import type { CashAccountWithBank } from "@/lib/cash-accounts/labels";
import type { CompanySettings, FiscalPeriod } from "@/types";
import { refKeys } from "./keys";
import { buildReferenceFallback } from "./seed";

// Fortknox: the seed keys are TanStack Query's hashKey of the refKeys, where Accounted used SWR's unstable_serialize.
const key = (k: readonly unknown[] | null) => hashKey(k ?? []);

const periods = [{ id: "p1" }] as unknown as FiscalPeriod[];
const cash = [{ id: "a1" }] as unknown as CashAccountWithBank[];
const settings = {
  company_id: "c1",
  company_name: "Bolaget AB",
} as unknown as CompanySettings;

describe("buildReferenceFallback", () => {
  it("keys the seed exactly as the hooks key their cache entries", () => {
    const fallback = buildReferenceFallback("c1", {
      fiscalPeriods: periods,
      cashAccounts: cash,
      settings,
    });
    expect(Object.keys(fallback).sort()).toEqual(
      [
        key(refKeys.fiscalPeriods("c1")),
        key(refKeys.cashAccounts("c1")),
        key(refKeys.companySettings("c1")),
      ].sort(),
    );
    expect(fallback[key(refKeys.fiscalPeriods("c1"))]).toBe(periods);
    expect(fallback[key(refKeys.cashAccounts("c1"))]).toBe(cash);
    expect(fallback[key(refKeys.companySettings("c1"))]).toBe(settings);
  });

  it("seeds a null settings row (no row yet) but omits settings when not fetched", () => {
    const withNull = buildReferenceFallback("c1", {
      fiscalPeriods: [],
      cashAccounts: [],
      settings: null,
    });
    expect(withNull[key(refKeys.companySettings("c1"))]).toBeNull();

    const notFetched = buildReferenceFallback("c1", {
      fiscalPeriods: [],
      cashAccounts: [],
    });
    expect(key(refKeys.companySettings("c1")) in notFetched).toBe(false);
  });

  it("seeds nothing without an active company", () => {
    expect(
      buildReferenceFallback(null, {
        fiscalPeriods: periods,
        cashAccounts: cash,
        settings,
      }),
    ).toEqual({});
  });
});
