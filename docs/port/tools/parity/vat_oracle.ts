/**
 * Oracle for the VAT module's parity fixtures (vat.api.01), recorded by record_vat.py.
 *
 * - printedNames: the name -> code table country-codes.ts builds from Intl.DisplayNames (printedNameToCode is private and
 *   Python has no CLDR region names), the same locales, order and folding; it becomes api/vat/printed_country_names.json.
 *   The countryCodeOfPrintedName fixture pins the port, table included, to the exported function.
 * - printedNameInputs: every assigned code's names in more languages than the table has, for that fixture's cases.
 * - constants: COUNTRY_OPTIONS, COUNTRY_CONSISTENCY_MESSAGES, EU_COUNTRIES, BOX_LABELS and the account VAT treatments and boxes.
 * - notDomesticSale: NOT_DOMESTIC_SALE.test(label).
 * - endMonthOf / endingIn / vatDeadline / endKey: the parts of lib/tax/deadline-config.ts vat.api.01 ported ahead, in the
 *   port's names (a 1-12 month).
 * - momsBoxes: VAT_ACCOUNT_TABLE with what is derived from it (moms-box-mapping.ts).
 * - endedPeriod / lastEnded / currentPeriod / initialSelection: period-defaults.ts and period-selection.ts on a UTC instant;
 *   the filed periods as "type:year:period" keys, "*" for every one.
 * - linkedPeriod: createLinkedReportPeriod of an instance's period.
 */

import { helarsmomsHasEuTrade } from "@/lib/reports/eu-trade";
import {
  fiscalYearEndKey,
  fiscalYearEndMonthIn,
  fiscalYearsEndingIn,
  getVatDeadlineForPeriod,
} from "@/lib/tax/deadline-config";
import { createLinkedReportPeriod } from "@/lib/tax/deadline-generator";
import { ACCOUNT_VAT_BOXES } from "@/lib/vat/account-vat-box";
import {
  ACCOUNT_VAT_TREATMENTS,
  NOT_DOMESTIC_SALE,
} from "@/lib/vat/account-vat-treatment";
import {
  COUNTRY_CONSISTENCY_MESSAGES,
  COUNTRY_OPTIONS,
  isAssignedCountryCode,
} from "@/lib/vat/country-codes";
import { EU_COUNTRIES } from "@/lib/vat/eu-countries";
import {
  ACCOUNT_TO_BOX,
  BOX_LABELS,
  importBasisAccounts,
  reverseChargeBasisAccounts,
  VAT_ACCOUNT_TABLE,
  VILANDE_VAT_ACCOUNTS,
} from "@/lib/vat/moms-box-mapping";
import {
  currentVatPeriod,
  lastEndedCalendarPeriod,
  mostRecentEndedVatPeriod,
} from "@/lib/vat/period-defaults";
import { resolveInitialVatPeriodSelection } from "@/lib/vat/period-selection";
import { LEGAL_VAT_RATES } from "@/lib/vat/supplier-invoice-line-checks";

function assignedCodes(): string[] {
  const letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ".split("");
  return letters
    .flatMap((a) => letters.map((b) => a + b))
    .filter((code) => isAssignedCountryCode(code));
}

/** The TS source's own order: alphabetical, then XI and XK last. */
function sourceOrder(): string[] {
  return [
    ...assignedCodes().filter((c) => c !== "XI" && c !== "XK"),
    "XI",
    "XK",
  ];
}

const fold = (value: string) =>
  value
    .trim()
    .toLowerCase()
    .replace(/\s+/g, " ")
    .replace(/\.+$/, "")
    .normalize("NFD")
    .replace(/\p{M}/gu, "");

const display = (locale: string, style: "long" | "short", code: string) =>
  new Intl.DisplayNames([locale], {
    type: "region",
    style,
    fallback: "none",
  }).of(code);

export function printedNames(): Record<string, string> {
  const map: Record<string, string> = {};
  const own = (code: string) => {
    try {
      return new Intl.Locale("und", { region: code }).maximize().language;
    } catch {
      return null;
    }
  };
  for (const locale of ["en", "sv", null, "de", "fr", "it", "es", "nl", "pt"]) {
    for (const code of sourceOrder()) {
      const language = locale ?? own(code);
      if (!language || language === "und") continue;
      for (const style of ["long", "short"] as const) {
        const name = display(language, style, code);
        if (name && !(fold(name) in map)) map[fold(name)] = code;
      }
    }
  }
  return map;
}

export function printedNameInputs(): string[] {
  const names = new Set<string>();
  for (const locale of [
    "en",
    "sv",
    "de",
    "fr",
    "it",
    "es",
    "nl",
    "pt",
    "da",
    "fi",
    "nb",
    "pl",
    "el",
    "ar",
    "ja",
    "tr",
    "vi",
  ]) {
    for (const code of sourceOrder()) {
      const name = display(locale, "long", code);
      if (!name) continue;
      names.add(name);
      names.add(name.toUpperCase());
      names.add(` ${name.normalize("NFD").replace(/\p{M}/gu, "")}. `);
    }
  }
  return [...names];
}

export function constants(): unknown {
  return {
    ACCOUNT_VAT_BOXES,
    ACCOUNT_VAT_TREATMENTS,
    BOX_LABELS,
    COUNTRY_CONSISTENCY_MESSAGES,
    COUNTRY_OPTIONS,
    EU_COUNTRIES,
  };
}

export function notDomesticSale(label: string): boolean {
  return NOT_DOMESTIC_SALE.test(label);
}

type Settings = Parameters<typeof fiscalYearEndMonthIn>[1];

export function endMonthOf(year: number, settings: Settings): number {
  return fiscalYearEndMonthIn(year, settings);
}

export function endingIn(years: number[], settings: Settings): unknown {
  return fiscalYearsEndingIn(years, settings).map((fy) => ({
    end_year: fy.endYear,
    end_month: fy.endMonth,
    start: fy.start,
  }));
}

export function endKey(endYear: number, endMonth: number): string {
  return fiscalYearEndKey({ endYear, endMonth });
}

export function vatDeadline(
  periodType: "monthly" | "quarterly" | "yearly",
  year: number,
  period: number,
  settings: Parameters<typeof getVatDeadlineForPeriod>[3],
): unknown {
  const instance = getVatDeadlineForPeriod(periodType, year, period, settings);
  if (!instance) return null;
  const { day, month, year: dueYear, period: label, periodLabel } = instance;
  return {
    day,
    month: month + 1,
    year: dueYear,
    period: label,
    period_label: periodLabel,
  };
}

export function linkedPeriod(period: string): unknown {
  return createLinkedReportPeriod(
    { day: 1, month: 0, year: 2026, period, periodLabel: period },
    "moms_yearly",
  );
}

export function euTradeRule(
  setting: boolean | null | undefined,
  books: boolean,
): boolean {
  return helarsmomsHasEuTrade(setting, books);
}

export function momsBoxes(): unknown {
  return {
    VAT_ACCOUNT_TABLE: Object.entries(VAT_ACCOUNT_TABLE),
    ACCOUNT_TO_BOX: Object.entries(ACCOUNT_TO_BOX),
    VILANDE_VAT_ACCOUNTS: [...VILANDE_VAT_ACCOUNTS],
    LEGAL_VAT_RATES,
    reverse_charge: reverseChargeBasisAccounts(),
    reverse_charge_by_rate: ([0.25, 0.12, 0.06] as const).map((rate) =>
      reverseChargeBasisAccounts(rate),
    ),
    import: importBasisAccounts(),
  };
}

type PeriodType = "monthly" | "quarterly" | "yearly";

export function endedPeriod(
  periodType: PeriodType,
  at: string,
  over40m: boolean,
  fiscalYearEndMonth: number | undefined,
): unknown {
  return mostRecentEndedVatPeriod(periodType, new Date(at), {
    over40m,
    fiscalYearEndMonth,
  });
}

export function lastEnded(
  periodType: "monthly" | "quarterly",
  at: string,
): unknown {
  return lastEndedCalendarPeriod(periodType, new Date(at));
}

export function currentPeriod(
  periodType: PeriodType,
  at: string,
  fiscalYearEndMonth: number | undefined,
): unknown {
  return currentVatPeriod(periodType, new Date(at), { fiscalYearEndMonth });
}

export function initialSelection(
  momsPeriod: PeriodType | null,
  at: string,
  over40m: boolean,
  fiscalYearEndMonth: number | undefined,
  filed: string[] | null,
): unknown {
  const { periodType, year, period } = resolveInitialVatPeriodSelection({
    momsPeriod,
    over40m,
    fiscalYearEndMonth,
    today: new Date(at),
    isFiled: filed
      ? (type, y, p) =>
          filed.includes("*") || filed.includes(`${type}:${y}:${p}`)
      : undefined,
  });
  return { period_type: periodType, year, period };
}
