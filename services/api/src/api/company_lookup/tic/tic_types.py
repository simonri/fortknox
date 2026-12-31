"""TIC's shapes (port of src/extensions/general/tic/lib/tic-types.ts): what Lens v2 answers, and the company profile folded from it.

The keys are the wire's, the profile's too: it is stored in companies.tic_snapshot. A field Lens may leave out is not required, and no
personnummer is ever part of a shape: nothing here needs one."""

from typing import Any, Literal, NotRequired, TypedDict

from api.company_lookup.types import LookupBankAccount, LookupSniCode, RegistryAddress


class TICAPIError(Exception):
  """A TIC call that failed: the upstream status when there was one, and a code (NOT_CONFIGURED, RATE_LIMIT_EXCEEDED, TIMEOUT,
  TOKEN_EXPIRED) when the failure has a name of its own."""

  def __init__(self, message: str, status_code: int | None = None, code: str | None = None) -> None:
    super().__init__(message)
    self.message = message
    self.status_code = status_code
    self.code = code


# ── The Lens search document (Typesense `/search-public/companies`) ──────────────────────────────────────────


class TICCompanyName(TypedDict):
  nameOrIdentifier: str
  companyNamingType: str
  companyNameDecidedAt: NotRequired[int]
  firstSeenAt: NotRequired[int]


class TICRegisteredAddress(TypedDict, total=False):
  streetAddress: str
  postalCode: str
  city: str
  countryCodeAlpha3: str


class TICCategory(TypedDict):
  categoryCode: int
  categoryCodeDescription: str


class TICFinancialSummary(TypedDict):
  # Unix seconds.
  periodStart: int
  periodEnd: int
  isAudited: NotRequired[bool]
  rs_NetSalesK: NotRequired[float]
  rs_OperatingProfitOrLossK: NotRequired[float]
  bs_TotalAssetsK: NotRequired[float]
  fn_NumberOfEmployees: NotRequired[float]
  km_OperatingMargin: NotRequired[float]
  km_NetProfitMargin: NotRequired[float]
  km_EquityAssetsRatio: NotRequired[float]


class TICSniCode(TypedDict, total=False):
  rank: int
  sni_2007Code: str
  sni_2007Name: str
  sni_2007Section: str


class TICBankAccount(TypedDict, total=False):
  accountNumber: str | int | float | None
  bankAccountType: str


class TICEmailAddress(TypedDict, total=False):
  emailAddress: str
  emailAddressType: str


class TICPhoneNumber(TypedDict, total=False):
  phoneNumberFormatted: str
  e164PhoneNumber: str
  phoneNumberType: str


class TICSignatory(TypedDict, total=False):
  signatureDescription: str
  firstSeenAt: int


class TICCompanyDocument(TypedDict):
  """A company in the search index. It carries bank accounts, industries, contacts and the signatory beside the company core, so a lookup
  reads them here instead of making five more calls."""

  companyId: int
  registrationNumber: str
  names: list[TICCompanyName]
  legalEntityType: str
  # Unix seconds.
  registrationDate: int
  mostRecentPurpose: NotRequired[str]
  mostRecentRegisteredAddress: NotRequired[TICRegisteredAddress]
  isRegisteredForVAT: NotRequired[bool]
  isRegisteredForFTax: NotRequired[bool]
  isRegisteredForPayroll: NotRequired[bool]
  isCeased: NotRequired[bool]
  # hasNeverBeenActive, isActive, isNoLongerActive or unknown.
  activityStatus: NotRequired[str]
  cSector: NotRequired[TICCategory]
  cOwnership: NotRequired[TICCategory]
  cNbrEmployeesInterval: NotRequired[TICCategory]
  cTurnoverInterval: NotRequired[TICCategory]
  mostRecentFinancialSummary: NotRequired[TICFinancialSummary]
  sniCodes: NotRequired[list[TICSniCode]]
  bankAccounts: NotRequired[list[TICBankAccount]]
  emailAddresses: NotRequired[list[TICEmailAddress]]
  phoneNumbers: NotRequired[list[TICPhoneNumber]]
  mostRecentSignatory: NotRequired[TICSignatory]


class TICCompanyHit(TypedDict):
  document: TICCompanyDocument


class TICCompanyResponse(TypedDict):
  facet_counts: list[Any]
  found: int
  hits: list[TICCompanyHit]


# ── The detail calls (`/companies/{id}/...`) ─────────────────────────────────────────────────────────────────


class TICBeneficialOwnerRaw(TypedDict, total=False):
  """Lens also answers personalIdentityNumber; it is left out here because it is never read or cached."""

  firstName: str | None
  middleName: str | None
  lastName: str | None
  fallbackName: str | None
  citizenshipCountryCode: str | None
  countryOfResidenceCode: str | None
  extentCode: str | None
  extentDescription: str | None


class TICBeneficialOwnerNotificationRaw(TypedDict, total=False):
  """Bolagsverket's notification of verklig huvudman, one per registration event: the latest is the one that counts."""

  fromDate: str | None
  notificationDate: str | None
  statusCode: str | None
  statusDescription: str | None
  bolagsverket_BeneficialOwner: list[TICBeneficialOwnerRaw] | None


type TICDocumentType = Literal[
  "annualReport",
  "interimReport",
  "auditReport",
  "articlesOfAssociation",
  "economicPlan",
  "certificateOfApproval",
  "minutes",
  "statutes",
  "receivedButNotRegistered",
  "receivedButTerminated",
  "other",
]


class TICFinancialReportMetadata(TypedDict, total=False):
  arrivalDate: str | None
  registrationDate: str | None
  periodStart: str | None
  periodEnd: str | None
  isInterimReport: bool | None
  isConsolidatedAccounts: bool | None
  auditor: str | None
  auditorFullName: str | None
  auditCompanyName: str | None


class TICDocument(TypedDict, total=False):
  """A document the company has filed. The file itself is fetched from `/documents/{id}` by the FRF_-prefixed id."""

  id: str | None
  type: TICDocumentType | str
  financialReportMetadata: TICFinancialReportMetadata


class TICFiscalYear(TypedDict, total=False):
  """A fiscal-year configuration the company has used; the month-days read "01-01" and "12-31"."""

  companyFiscalYearId: int
  companyId: int
  startMonthDay: str | None
  endMonthDay: str | None
  startEndDescription: str | None
  firstSeenAtUtc: str | None
  lastUpdatedAtUtc: str | None


class TICPayroll2(TypedDict, total=False):
  companyPayroll2Id: int
  periodStart: str | None
  periodEnd: str | None
  payrollPeriods: float | None
  sumPayrollTax: float | None
  numberOfPeriods: float | None
  numberOfPeriodsWithZero: float | None
  personnelCostsInAnnualReport: float | None
  calculatedPersonnelCosts: float | None
  deviationInCosts: float | None
  deviationInCostsChange: float | None
  deviation: float | None
  numberOfEmployees: float | None
  numberOfLateFeesForPeriod: float | None
  taxSurchangeAmountForPeriod: float | None
  lastUpdatedAtUtc: str | None


class TICPayrollMomsAg(TypedDict, total=False):
  skatteverket_MOMS_AGId: int
  period: float | None
  belopp: float | None
  externtid: float | None
  forandring: float | None
  forandringProcent: float | None


class TICPayrollSummary(TypedDict, total=False):
  """`payroll2` is the per-period breakdown with its deviation from the annual report, `payrolls` Skatteverket's older MOMS/AG totals."""

  payroll2: list[TICPayroll2]
  payrolls: list[TICPayrollMomsAg]


class TICRepresentativeInfo(TypedDict, total=False):
  companyRepresentativeInformationId: int
  numberOfBoardMembers: int | None
  numberOfDeputyBoardMembers: int | None
  hasVacancy: bool | None
  boardFromDate: str | None
  missingCEODate: str | None
  missingAuditor: str | None
  boardNotFullyDate: str | None
  lastChangeDate: str | None
  lastUpdatedAtUtc: str | None


class TICCompanyPerson(TypedDict, total=False):
  companyPersonId: int
  positionType: str | None
  positionDescription: str | None
  positionStart: str | None
  positionEnd: str | None
  roleByPersonName: str | None
  roleByPersonalIdentityNumber: str | None
  roleByCompanyName: str | None
  roleByCompanyRegistrationNumber: str | None
  auditorTypeDescription: str | None
  residenceLocationTypeDescription: str | None


class TICRepresentatives(TypedDict, total=False):
  """The board's counts and vacancies, and the people with their positions."""

  representativeInformation: list[TICRepresentativeInfo]
  representatives: list[TICCompanyPerson]


class TICCompanyStatusDescription(TypedDict, total=False):
  code: str
  name_EN: str | None
  name_SE: str | None
  isCeased: bool | None


class TICCompanyStatusEntry(TypedDict, total=False):
  """A current or historical status (active, in liquidation, struck off)."""

  companyStatusId: int
  companyId: int
  companyStatusType: str
  companyStatusDescription: TICCompanyStatusDescription
  statusDate: str | None
  statusDescription: str | None
  statusData: str | None
  statusDataDescription: str | None
  firstSeenAtUtc: str | None
  lastSeenAtUtc: str | None
  lastUpdatedAtUtc: str | None
  # red, yellow, green or neutral.
  statusColor: str


# ── The company profile (companies.tic_snapshot) ─────────────────────────────────────────────────────────────


class TICFinancialReportSummary(TypedDict, total=False):
  """An annual report in the shape Lens v1 answered, derived from a TICDocument."""

  financialReportSummaryId: int
  title: str
  arrivalDate: str
  registrationDate: str
  periodStart: str
  periodEnd: str
  isInterimReport: bool
  isConsolidatedAccounts: bool
  isAudited: bool
  auditOpinion: str


class TICBeneficialOwner(TypedDict):
  """A verklig huvudman (Lag 2017:631). The extent code is Bolagsverket's, kept as written ("OWNS_25_TO_50_PERCENT")."""

  name: str
  extentCode: str | None
  extentDescription: str | None
  citizenshipCountryCode: str | None
  countryOfResidenceCode: str | None
  registeredAt: str | None


class TICProfileFiscalYear(TypedDict):
  startMonthDay: str | None
  endMonthDay: str | None
  description: str | None


class TICProfileSignatory(TypedDict):
  description: str


class TICProfileRepresentative(TypedDict):
  name: str | None
  positionType: str | None
  positionDescription: str | None
  positionStart: str | None
  positionEnd: str | None


class TICProfileBoardSummary(TypedDict):
  numberOfBoardMembers: int | None
  numberOfDeputyBoardMembers: int | None
  hasVacancy: bool | None
  missingCEODate: str | None
  missingAuditor: str | None
  lastChangeDate: str | None


class TICProfilePayrollPeriod(TypedDict):
  periodStart: str | None
  periodEnd: str | None
  numberOfEmployees: float | None
  sumPayrollTax: float | None
  calculatedPersonnelCosts: float | None
  personnelCostsInAnnualReport: float | None
  deviation: float | None
  numberOfLateFeesForPeriod: float | None


class TICProfileStatus(TypedDict):
  code: str | None
  description: str | None
  color: Literal["red", "yellow", "green", "neutral"] | None
  statusDate: str | None
  isCeased: bool | None


class TICProfileRegistration(TypedDict):
  fTax: bool
  vat: bool
  payroll: bool


class TICProfileSector(TypedDict):
  code: int
  description: str


class TICProfileFinancials(TypedDict):
  periodStart: int
  periodEnd: int
  netSalesK: float | None
  operatingProfitK: float | None
  totalAssetsK: float | None
  numberOfEmployees: float | None
  operatingMargin: float | None
  netProfitMargin: float | None
  equityAssetsRatio: float | None


class TICCompanyProfile(TypedDict):
  companyId: int
  orgNumber: str
  companyName: str
  legalEntityType: str
  # A millisecond epoch, 0 when Lens has none.
  registrationDate: int | float
  activityStatus: str | None
  purpose: str | None
  address: RegistryAddress | None
  registration: TICProfileRegistration
  sector: TICProfileSector | None
  employeeRange: str | None
  turnoverRange: str | None
  email: str | None
  phone: str | None
  sniCodes: list[LookupSniCode]
  bankAccounts: list[LookupBankAccount]
  # Empty for a company with none registered and for one that is exempt (a listed company): Lens v2 does not tell them apart.
  beneficialOwners: list[TICBeneficialOwner]
  financials: TICProfileFinancials | None
  financialReports: list[TICFinancialReportSummary]
  # False when the documents call failed, so the empty list means "could not ask": the closed-year reopen refuses on a registered report
  # and must not read it as "none" (crm#1290).
  financialReportsComplete: bool
  fiscalYear: TICProfileFiscalYear | None
  fiscalYearHistory: list[TICProfileFiscalYear]
  signatory: list[TICProfileSignatory]
  board: TICProfileBoardSummary | None
  representatives: list[TICProfileRepresentative]
  payrolls: list[TICProfilePayrollPeriod]
  statuses: list[TICProfileStatus]
  # The keys whose detail call failed. The snapshot cache keeps the last answered value for them, except the annual report list, and asks
  # again sooner.
  incompleteSections: list[str]
  fetchedAt: str
