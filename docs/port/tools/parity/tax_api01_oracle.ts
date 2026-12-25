/**
 * Oracle for tax.api.01: the tax deadline schedule (lib/tax/deadline-config.ts and the pure half of
 * lib/tax/deadline-generator.ts), the ICS feed (lib/calendar/ics-generator.ts over the ics package) and the character
 * splitting its line folding uses (runes2). Recorded by record_tax_api01.py; nothing here is Accounted code beyond the
 * calls it makes. Settings travel in the port's shape: a notice's keys are snake_case.
 */

import { createRequire } from "node:module";
import { generateCalendarFeed } from "@/lib/calendar/ics-generator";
import * as config from "@/lib/tax/deadline-config";
import * as generator from "@/lib/tax/deadline-generator";

type Row = Record<string, unknown>;

/** The ics package's own dependency, from the parity copy (the recorder's working directory). */
const { runes } = createRequire(`${process.cwd()}/package.json`)("runes2") as {
  runes: (text: string) => string[];
};

/** toDeadlineSettings of a fixture settings row, its notices in the TS's camelCase, helarsmoms_settled kept. */
function settingsOf(row: Row): config.CompanySettingsForDeadlines {
  const { tax_assessment_notices: notices, ...rest } = row;
  const settings = generator.toDeadlineSettings({
    ...rest,
    ...(notices === undefined
      ? {}
      : {
          tax_assessment_notices: (notices as Row[]).map((n) => ({
            id: n.id as string,
            fiscalPeriodName: n.fiscal_period_name as string,
            decisionType: n.decision_type as "final" | "reassessment",
            paymentDueDate: n.payment_due_date as string,
          })),
        }),
    ...(rest.fiscal_years === undefined
      ? {}
      : {
          fiscal_years: (rest.fiscal_years as Row[]).map((fy) => ({
            start: fy.start as string,
            end: fy.end as string,
            ...(fy.declared_first ? { declaredFirst: true } : {}),
          })),
        }),
  });
  return { ...settings, helarsmoms_settled: row.helarsmoms_settled as never };
}

/** Every config's constant half, in order. */
export function configFacts(): unknown {
  return config.TAX_DEADLINE_CONFIGS.map((c) => [
    c.type,
    c.titleTemplate,
    c.description,
    c.priority,
    c.linkedReportType,
    c.skipBankingDayAdjustment ?? false,
  ]);
}

/** Every instance the settings give over the years, one line each: type, date, period, label, notice, linked period. */
export function schedule(row: Row, years: number[]): string[] {
  const settings = settingsOf(row);
  return config
    .getApplicableDeadlineConfigs(settings)
    .flatMap((c) =>
      years.flatMap((year) =>
        c
          .generateDates(year, settings)
          .map((i) =>
            [
              c.type,
              i.year,
              i.month,
              i.day,
              i.period,
              i.periodLabel,
              i.taxAssessmentNoticeId ?? "",
              JSON.stringify(generator.createLinkedReportPeriod(i, c.type)),
            ].join("|"),
          ),
      ),
    );
}

/** What detection expects on a day, the settled helårsmoms periods and the räkenskapsår helpers. */
export function detection(row: Row, openRows: Row[], today: string): unknown {
  const settings = settingsOf(row);
  const now = new Date(`${today}T10:00:00Z`);
  const settled = generator.helarsmomsSettledByOpenRows(
    settings,
    openRows as never,
    today,
  );
  const year = Number(today.slice(0, 4));
  const upcoming = openRows.map((r) => ({
    ...r,
    company_id: "c",
    is_completed: r.is_completed ?? false,
    dismissed_at: r.dismissed_at ?? null,
  })) as never;
  const rows = [{ ...settings, company_id: "c" }] as never;
  return {
    expected: [
      ...generator.getExpectedUpcomingDeadlineKeys(
        { ...settings, helarsmoms_settled: settled },
        [],
        now,
      ),
    ].sort(),
    settled: settled ?? null,
    missing: generator.findSettingsMissingUpcomingDeadlines(
      rows,
      upcoming,
      [],
      now,
    ).length,
    stale: generator.findSettingsWithStaleUpcomingDeadlines(
      rows,
      upcoming,
      [],
      now,
    ).length,
    end_month_in: [year - 1, year, year + 1].map((y) =>
      config.fiscalYearEndMonthIn(y, settings),
    ),
    end_month_on: config.fiscalYearEndMonthOn(today, settings),
    start: config.bookkeepingStartFor(settings),
    agi_payment: [1, 7, 11, 12].map((m) =>
      config.getAgiPaymentDueDate(year, m, settings),
    ),
  };
}

/** The feed with its DTSTAMP values (the clock's) replaced by X. */
export async function feed(
  deadlines: Row[],
  invoices: Row[],
  includeTaxDeadlines: boolean,
  includeInvoices: boolean,
): Promise<string> {
  const ics = await generateCalendarFeed({ deadlines, invoices } as never, {
    includeTaxDeadlines,
    includeInvoices,
  });
  return ics.replace(/^DTSTAMP:.*\r$/gm, "DTSTAMP:X\r");
}

export function splitRunes(text: string): string[] {
  return runes(text);
}
