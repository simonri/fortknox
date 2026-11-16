/**
 * Type-only stub of Accounted's src/extensions/general/tic/lib/tic-types.ts (company_lookup.api.03), for TicWorkspace
 * (integrations_core.web.05): TICCompanyProfile, the /profile response shape, and the types it names, copied verbatim.
 * company_lookup owns the file (and the API's profile route) and replaces this with its own port.
 */

/** Flattened from v2 `/documents` (filtered to `type === 'annualReport'`). */
export interface TICFinancialReportSummary {
  financialReportSummaryId?: number;
  title?: string;
  arrivalDate?: string;
  registrationDate?: string;
  periodStart?: string;
  periodEnd?: string;
  isInterimReport?: boolean;
  isConsolidatedAccounts?: boolean;
  isAudited?: boolean;
  auditOpinion?: string;
}

/** Flattened beneficial owner record: verklig huvudman per
 * Lag (2017:631). Personnummer intentionally omitted to keep PII out of the
 * cached profile; we only need name + ownership extent for downstream use
 * (e.g. dropping "are you the sole owner?" verification questions). */
export interface TICBeneficialOwner {
  name: string;
  // Bolagsverket extent codes describe the share of ownership / control,
  // e.g. "OWNS_25_TO_50_PERCENT", "OWNS_OVER_50_PERCENT". Kept verbatim so
  // downstream Swedish-language formatting can map them.
  extentCode: string | null;
  extentDescription: string | null;
  citizenshipCountryCode: string | null;
  countryOfResidenceCode: string | null;
  registeredAt: string | null;
}

/**
 * v2 `/companies/{id}/fiscal-years` returns `CompanyFiscalYear_Dto[]`.
 * Each row records a fiscal-year configuration the company has used.
 * `startMonthDay` / `endMonthDay` are strings like "01-01" / "12-31".
 */
/** Normalized fiscal-year entry surfaced by /profile and /lookup. */
export interface TICProfileFiscalYear {
  startMonthDay: string | null;
  endMonthDay: string | null;
  description: string | null;
}

/** Normalized signatory row surfaced by /profile. */
export interface TICProfileSignatory {
  description: string;
}

/** Normalized representative row surfaced by /profile. */
export interface TICProfileRepresentative {
  name: string | null;
  positionType: string | null;
  positionDescription: string | null;
  positionStart: string | null;
  positionEnd: string | null;
}

/** Normalized board-composition summary surfaced by /profile. */
export interface TICProfileBoardSummary {
  numberOfBoardMembers: number | null;
  numberOfDeputyBoardMembers: number | null;
  hasVacancy: boolean | null;
  missingCEODate: string | null;
  missingAuditor: string | null;
  lastChangeDate: string | null;
}

/** Normalized payroll period surfaced by /profile. */
export interface TICProfilePayrollPeriod {
  periodStart: string | null;
  periodEnd: string | null;
  numberOfEmployees: number | null;
  sumPayrollTax: number | null;
  calculatedPersonnelCosts: number | null;
  personnelCostsInAnnualReport: number | null;
  deviation: number | null;
  numberOfLateFeesForPeriod: number | null;
}

/** Normalized status entry surfaced by /profile and /lookup. */
export interface TICProfileStatus {
  code: string | null;
  description: string | null;
  color: "red" | "yellow" | "green" | "neutral" | null;
  statusDate: string | null;
  isCeased: boolean | null;
}

/** Normalized company profile for workspace display */
export interface TICCompanyProfile {
  companyId: number;
  orgNumber: string;
  companyName: string;
  legalEntityType: string;
  registrationDate: number;
  activityStatus: string | null;
  purpose: string | null;
  address: {
    street: string | null;
    postalCode: string | null;
    city: string | null;
  } | null;
  registration: { fTax: boolean; vat: boolean; payroll: boolean };
  sector: { code: number; description: string } | null;
  employeeRange: string | null;
  turnoverRange: string | null;
  email: string | null;
  phone: string | null;
  sniCodes: { code: string; name: string }[];
  bankAccounts: { type: string; accountNumber: string; bic: string | null }[];
  // Owners registered as verklig huvudman. Empty when the company has none
  // (e.g. listed companies are exempt) or when the dataset returned nothing.
  // v1 used to expose an explicit `exempts` array distinguishing the two;
  // v2 dropped that, so we infer "no owners and no error" === "exempt or none"
  // without surfacing the distinction.
  beneficialOwners: TICBeneficialOwner[];
  financials: {
    periodStart: number;
    periodEnd: number;
    netSalesK: number | null;
    operatingProfitK: number | null;
    totalAssetsK: number | null;
    numberOfEmployees: number | null;
    operatingMargin: number | null;
    netProfitMargin: number | null;
    equityAssetsRatio: number | null;
  } | null;
  financialReports: TICFinancialReportSummary[];
  fiscalYear: TICProfileFiscalYear | null;
  fiscalYearHistory: TICProfileFiscalYear[];
  signatory: TICProfileSignatory[];
  board: TICProfileBoardSummary | null;
  representatives: TICProfileRepresentative[];
  payrolls: TICProfilePayrollPeriod[];
  statuses: TICProfileStatus[];
  fetchedAt: string;
}
