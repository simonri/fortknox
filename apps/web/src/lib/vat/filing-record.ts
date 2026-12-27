/**
 * Web copy of Accounted's src/lib/vat/filing-record.ts (vat.api.01), in part, with the TS bodies: the record of a filed
 * momsdeklaration and where a period lies in time. The API's port is api/vat/filing_record.py; the period keys
 * (vatFilingKey, indexVatFilings, vatFilingTaxPeriod) come with VatDeclarationView.
 */

export type VatFilingPeriodType = "monthly" | "quarterly" | "yearly";

export interface VatFilingRecord {
  /** The completed deadline row that carries the record. */
  deadline_id: string;
  period_type: VatFilingPeriodType;
  /** Calendar year of the period; for yearly, the year the räkenskapsår ends. */
  year: number;
  /** 1-12 for monthly, 1-4 for quarterly, 1 for yearly. */
  period: number;
  /** `deadlines.tax_period`: `YYYY-MM`, `YYYY-QN`, or `YYYY` / `YYYY-1/YYYY` yearly. */
  tax_period: string;
  /** First day of the declared period, `YYYY-MM-DD`. */
  period_start: string;
  /** Last day of the declared period, `YYYY-MM-DD`. */
  period_end: string;
  /** Swedish calendar date the declaration was filed, `YYYY-MM-DD`. */
  filed_on: string;
  /**
   * 'skatteverket' when the kvittens cron confirmed the filing at Skatteverket
   * (deadline status 'confirmed'); 'manual' for a filing recorded by a person
   * (the momsdeklaration page, the deadlines page, the API or MCP).
   */
  source: "skatteverket" | "manual";
  /** Skatteverket's reference (kvittensnummer) as typed by the user, if any. */
  reference: string | null;
}

function isoDate(date: Date): string {
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${date.getFullYear()}-${month}-${day}`;
}

/**
 * First and last calendar day of the period as `YYYY-MM-DD`. A yearly period
 * spans the twelve months ending in `fiscalYearEndMonth` of `year`. A first
 * or changed räkenskapsår may be longer or shorter (BFL 3 kap 3 §): the filing
 * record puts the recorded year's own first day on it, where the years are at
 * hand (filing-record-store.ts); the end is right either way.
 */
export function vatFilingPeriodRange(
  periodType: VatFilingPeriodType,
  year: number,
  period: number,
  fiscalYearEndMonth: number,
): { start: string; end: string } {
  const endMonth =
    periodType === "monthly"
      ? period
      : periodType === "quarterly"
        ? period * 3
        : fiscalYearEndMonth;
  const months =
    periodType === "monthly" ? 1 : periodType === "quarterly" ? 3 : 12;
  // Month arithmetic through Date rolls the year over: day 1 of the month
  // after the span's start, and day 0 of the month after its end.
  return {
    start: isoDate(new Date(year, endMonth - months, 1)),
    end: isoDate(new Date(year, endMonth, 0)),
  };
}

/** Last calendar day of the period as `YYYY-MM-DD`. */
export function vatFilingPeriodEnd(
  periodType: VatFilingPeriodType,
  year: number,
  period: number,
  fiscalYearEndMonth: number,
): string {
  return vatFilingPeriodRange(periodType, year, period, fiscalYearEndMonth).end;
}
