import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/salary/vacation-year.ts (salary.api.10), which the settings semesterår control
 * (VacationYearSettings, tenancy.web.01) reads; salary replaces it with the port. Row:
 * docs/port/manifest/stubs/tenancy.csv.
 */

export type VacationYearBasis = "calendar" | "statutory_apr_mar";

/** GET /api/settings/vacation-year-basis: the settings service's verdict. */
export interface VacationBasisChangeAnswer {
  changeable: boolean;
  /** The service's refusal code when not changeable. */
  reason: string | null;
}

/**
 * How the semesterår control renders: a choice while the settings service
 * accepts a change, otherwise locked with the reason the service gave.
 */
export type VacationBasisControl =
  | { state: "checking" }
  | { state: "choice" }
  | { state: "locked"; reason: "open_balances" | "check_failed" };

export function getCurrentVacationYear(
  _asOfIso: string,
  _basis: VacationYearBasis,
): { start: string; end: string } {
  throw new PortStub("src/lib/salary/vacation-year.ts:getCurrentVacationYear");
}

export function vacationBasisControl(
  _answer: VacationBasisChangeAnswer | undefined,
  _failed: boolean,
): VacationBasisControl {
  throw new PortStub("src/lib/salary/vacation-year.ts:vacationBasisControl");
}
