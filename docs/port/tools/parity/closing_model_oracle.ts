/**
 * Oracle for closing.api.03 (part 1): the steps of the canonical årsredovisning that need no database, the identifier of a
 * moderföretag and the signatures put on a locked version's iXBRL input. Recorded by
 * docs/port/tools/parity/record_closing_api03_model.py.
 */
import {
  applyK3Disclosures,
  k3FirstYearStatus as firstYear,
  reportMetrics as metrics,
} from "@/lib/bokslut/arsredovisning/model";
import { isValidParentCompanyIdentifier } from "@/lib/bokslut/arsredovisning/parent-company-identifier";
import { overlayVersionSignatures } from "@/lib/bokslut/arsredovisning/version-ixbrl";
import {
  withoutAgmWarnings,
  withoutSignatureWarnings,
} from "@/lib/bokslut/ixbrl/input-warnings";

type Row = Record<string, any>;

export const k3FirstYear = (input: Row) => firstYear(input as never);

export const reportMetrics = (
  report: Row,
  employees: Row[],
  previousOverride: number | null,
) => metrics(report as never, employees as never, previousOverride);

export function k3Disclosures(
  report: Row,
  k3: Row,
  eligibility: Row,
  profile: Row,
  firstYearStatus: string,
) {
  applyK3Disclosures(
    report as never,
    k3 as never,
    eligibility as never,
    profile as never,
    firstYearStatus as never,
  );
  return report;
}

export const parentCompanyIdentifier = (value: string) =>
  isValidParentCompanyIdentifier(value);

export function versionSignatures(input: Row, rows: Row[], complete: boolean) {
  overlayVersionSignatures(input as never, rows as never, { complete });
  return input;
}

export const inputWarnings = (
  warnings: string[],
  date: boolean,
  decision: boolean,
) => [
  withoutSignatureWarnings(warnings),
  withoutAgmWarnings(warnings, { date, decision }),
];
