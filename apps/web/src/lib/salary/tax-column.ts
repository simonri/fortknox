// Web copy of Accounted's src/lib/salary/tax-column.ts (the age limit follows the income year here; the server port lives in api.salary).
import { extractBirthDate } from "./personnummer-format";

/**
 * Skattetabell columns (1-6) per Skatteverket. The numbering matches the
 * column order in the imported tax-table data (lib/salary/tax-tables-fallback.ts)
 * and the project payroll reference (.claude/skills/swedish-payroll/references/tax-tables.md).
 */
export interface TaxColumnOption {
  value: number;
  /** Short label for the select option. */
  label: string;
  /** One-line clarification shown under the select / in the option. */
  description: string;
}

/**
 * The age at årets ingång that separates the columns: 66 through income year
 * 2026, 67 from 2027. The server port is api.salary.tax_column.
 */
export function taxColumnAgeLimit(year: number): number {
  return year >= 2027 ? 67 : 66;
}

export function taxColumnOptions(year: number): TaxColumnOption[] {
  const age = taxColumnAgeLimit(year);
  return [
    {
      value: 1,
      label: `Anställd under ${age} år`,
      description: "Standard: det vanligaste valet",
    },
    {
      value: 2,
      label: `Pensionär ${age}+ år`,
      description: `Pension till den som fyllt ${age} år vid årets ingång`,
    },
    {
      value: 3,
      label: `Anställd ${age}+ år`,
      description: "Lön med förhöjt jobbskatteavdrag",
    },
    {
      value: 4,
      label: `Sjuk- eller aktivitetsersättning, under ${age} år`,
      description: "Ersättning från Försäkringskassan",
    },
    {
      value: 5,
      label: "Kolumn 5 (särskilda fall)",
      description: "Varierar per år enligt SKVFS",
    },
    year >= 2027
      ? {
          value: 6,
          label: `Pension före ${age} år`,
          description: `Född ${year - age} eller senare`,
        }
      : {
          value: 6,
          label: "Pension före 65 år",
          description: "Född 1951 eller senare",
        },
  ];
}

export function getTaxColumnOption(
  value: number,
  year: number,
): TaxColumnOption | undefined {
  return taxColumnOptions(year).find((o) => o.value === value);
}

/**
 * Derive the tax column for a salaried EMPLOYEE from their birth year.
 *
 * Only the unambiguous, dominant case is auto-derived: an employee who has NOT
 * reached the age limit by the start of the income year → column 1. Skatteverket draws this
 * line by birth year ("född 1960 eller senare" = kolumn 1 for both 2026 and 2027),
 * so we compare birth year, not exact date.
 *
 * Past it the column is genuinely ambiguous from age alone: column 2 (pension)
 * vs column 3 (working senior with förhöjt jobbskatteavdrag) depends on the
 * income type, which the system can't infer. In that case this returns null and
 * the UI asks the user to pick from the named column list.
 *
 * @param personnummer Full (YYYYMMDDNNNN) or masked (YYYYMMDD-XXXX): only the
 *                      leading 8 birthdate digits are used.
 * @param year         The income/payment year the column applies to.
 * @returns 1 for a employee confidently under the age limit, otherwise null.
 */
export function deriveTaxColumn(
  personnummer: string,
  year: number,
): number | null {
  const digits = personnummer.replace(/\D/g, "");
  if (digits.length < 8) return null;

  const { year: birthYear } = extractBirthDate(personnummer);
  if (!birthYear || birthYear < 1900 || birthYear > year) return null;

  // "fyllt 66 år vid årets ingång" → 66+ group. Born in (year - 66) or later
  // means they have not turned 66 by Jan 1 of `year` → column 1.
  return birthYear >= year - taxColumnAgeLimit(year) ? 1 : null;
}
