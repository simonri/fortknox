import { readFileSync } from "node:fs";
import path from "node:path";
import { gunzipSync } from "node:zlib";
import { describe, expect, it } from "vitest";
import type { FiscalYearForDeadlines } from "@/lib/tax/deadline-config";
import {
  fiscalYearEndMonthIn,
  fiscalYearEndMonthOn,
  fiscalYearForDeadlines,
} from "@/lib/tax/deadline-config";
import {
  indexVatFilings,
  type VatFilingPeriodType,
  type VatFilingRecord,
  vatFilingKey,
  vatFilingTaxPeriod,
} from "@/lib/vat/filing-record";
import { resolveInitialVatPeriodSelection } from "@/lib/vat/period-selection";
import type { VatDeclarationRutor } from "@/types";
import {
  runVatDeclarationChecks,
  selfAssessedVatWithoutAnyInputVat,
  type VatDeclarationCheckContext,
} from "./vat-declaration-checks";
import {
  isFilingBlocked,
  type RcBasisGapScan,
  rcBasisTotalsByRate,
  withRcBasisGapFindings,
} from "./vat-filing-gate";
import { buildFiledAmounts } from "./vat-manual-filing";

/**
 * What the momsdeklaration's page computes in the browser, against the Node recordings the API's ports are held to
 * (services/api/src/api/tests/parity): the page and the server may not differ on a finding, a filed krona, the gate or
 * the period the page opens on.
 */
interface Recorded<A extends unknown[], R> {
  args: A;
  result: R;
}

function recorded<A extends unknown[], R>(name: string): Recorded<A, R>[] {
  const text = gunzipSync(
    readFileSync(
      path.resolve(
        __dirname,
        "../../../../../services/api/src/api/tests/parity",
        `${name}.expected.json.gz`,
      ),
    ),
  ).toString("utf8");
  return (
    JSON.parse(text, (_key, value) => {
      if (value?.$undefined) return undefined;
      return value?.$num ? Number(value.$num) : value;
    }) as { cases: Recorded<A, R>[] }
  ).cases;
}

/** The product's name is the one intended difference. */
const rebranded = (findings: unknown) =>
  JSON.parse(JSON.stringify(findings).replaceAll("Accounted", "Fortknox"));
const plain = (value: unknown) => JSON.parse(JSON.stringify(value));

type Totals = Record<string, { debit: number; credit: number }>;

describe("the momsdeklaration's checks in the browser", () => {
  it("finds what Node recorded on every declaration", () => {
    const cases = recorded<
      [VatDeclarationRutor, Totals | null, VatDeclarationCheckContext],
      { findings: unknown; selfAssessed: boolean }
    >("reports/vat_checks");
    expect(cases.length).toBe(900);
    for (const { args, result } of cases) {
      const [rutor, totals, context] = args;
      const found = runVatDeclarationChecks(
        rutor,
        totals ? new Map(Object.entries(totals)) : undefined,
        context,
      );
      expect(plain(found)).toEqual(rebranded(result.findings));
      expect(selfAssessedVatWithoutAnyInputVat(rutor)).toBe(
        result.selfAssessed,
      );
    }
  });

  it("gates the filing as Node recorded, with and without the evidence per momssats", () => {
    const cases = recorded<
      [
        VatDeclarationRutor,
        Totals,
        { explicit: string[]; rates: Record<string, number> },
        RcBasisGapScan,
        boolean,
      ],
      { rcBasisByRate: unknown; findings: unknown; blocked: boolean }
    >("reports/vat_gate");
    expect(cases.length).toBe(500);
    for (const { args, result } of cases) {
      const [rutor, totals, own, scan, withEvidence] = args;
      const rcBasisByRate = rcBasisTotalsByRate(
        new Map(Object.entries(totals)),
        {
          explicitAccounts: new Set(own.explicit),
          rcBasisRateByAccount: new Map(Object.entries(own.rates)),
        } as Parameters<typeof rcBasisTotalsByRate>[1],
      );
      const findings = withRcBasisGapFindings(
        runVatDeclarationChecks(rutor),
        scan,
        withEvidence ? { rutor, rcBasisByRate } : undefined,
      );
      expect(rcBasisByRate).toEqual(result.rcBasisByRate);
      expect(plain(findings)).toEqual(rebranded(result.findings));
      expect(isFilingBlocked(findings)).toBe(result.blocked);
    }
  });

  it("files the whole kronor Node recorded", () => {
    const cases = recorded<
      [VatDeclarationRutor],
      { filed: ReturnType<typeof buildFiledAmounts> }
    >("reports/vat_filing");
    expect(cases.length).toBeGreaterThan(100);
    for (const { args, result } of cases) {
      expect(plain(buildFiledAmounts(args[0]))).toEqual(plain(result.filed));
    }
  });
});

describe("the period the momsdeklaration opens on", () => {
  it("is the one Node recorded, past the filed ones", () => {
    const cases = recorded<
      [
        VatFilingPeriodType | null,
        string,
        boolean,
        number | undefined,
        string[] | null,
      ],
      { period_type: string; year: number; period: number }
    >("vat/initial_vat_period_selection");
    expect(cases.length).toBeGreaterThan(3000);
    for (const { args, result } of cases) {
      const [momsPeriod, at, over40m, fiscalYearEndMonth, filed] = args;
      const { periodType, year, period } = resolveInitialVatPeriodSelection({
        momsPeriod,
        over40m,
        fiscalYearEndMonth: fiscalYearEndMonth ?? undefined,
        today: new Date(at),
        isFiled: filed
          ? (type, y, p) =>
              filed.includes("*") || filed.includes(vatFilingKey(type, y, p))
          : undefined,
      });
      expect({ period_type: periodType, year, period }).toEqual(result);
    }
  });

  it("carries the tax period and the end month Node recorded", () => {
    for (const { args, result } of recorded<
      [VatFilingPeriodType, number, number, number],
      string
    >("vat/vat_filing_tax_period"))
      expect(vatFilingTaxPeriod(...args)).toBe(result);
    const calendars = recorded<Parameters<typeof fiscalYearEndMonthIn>, number>(
      "vat/deadline_config_end_month_in",
    );
    expect(calendars.length).toBeGreaterThan(2000);
    for (const { args, result } of calendars)
      expect(fiscalYearEndMonthIn(...args)).toBe(result);
  });

  it("reads the räkenskapsår running on a day from the recorded years", () => {
    const fy = (
      start: string,
      end: string,
      name = "Räkenskapsår",
    ): FiscalYearForDeadlines =>
      fiscalYearForDeadlines({ name, period_start: start, period_end: end });
    // Omläggning: a year to June, then a short one to December.
    const relaid = {
      entity_type: "aktiebolag",
      fiscal_year_start_month: 1,
      fiscal_years: [
        fy("2025-07-01", "2026-06-30"),
        fy("2026-07-01", "2026-12-31"),
      ],
    };
    expect(
      ["2026-03-01", "2026-06-30", "2026-07-01"].map((day) =>
        fiscalYearEndMonthOn(day, relaid),
      ),
    ).toEqual([6, 6, 12]);
    expect(
      fiscalYearEndMonthOn("2026-03-01", {
        ...relaid,
        entity_type: "enskild_firma",
      }),
    ).toBe(12);
    // Before a first year starting mid-month no year runs: the settings month.
    expect(
      fiscalYearEndMonthOn("2026-02-01", {
        ...relaid,
        fiscal_years: [fy("2026-03-15", "2026-06-30")],
      }),
    ).toBe(12);
    expect(
      fy("2026-01-01", "2026-12-31", "Första räkenskapsåret 2026"),
    ).toEqual({ start: "2026-01-01", end: "2026-12-31", declaredFirst: true });
    expect(relaid.fiscal_years[0]).not.toHaveProperty("declaredFirst");
  });

  it("keeps the newest of two filings of one period", () => {
    const record = (filed_on: string) =>
      ({
        period_type: "quarterly",
        year: 2026,
        period: 2,
        filed_on,
      }) as VatFilingRecord;
    for (const pair of [
      [record("2026-08-01"), record("2026-08-09")],
      [record("2026-08-09"), record("2026-08-01")],
    ])
      expect(indexVatFilings(pair).get("quarterly:2026:2")?.filed_on).toBe(
        "2026-08-09",
      );
  });
});
