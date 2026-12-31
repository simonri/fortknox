"""The company lookup's provider-neutral shapes (port of src/lib/company-lookup/types.ts). The keys are the wire's."""

from typing import Final, Literal, NotRequired, TypedDict


class EnrichmentCompanyRole(TypedDict):
  """A person's position in a Swedish company, from the BankID enrichment."""

  companyId: int
  companyRegistrationNumber: str
  legalName: str
  legalEntityType: str
  positionTypes: list[str]
  positionDescriptions: list[str]
  positionStart: str
  # Absent in every payload seen so far: the register keeps positions open.
  positionEnd: str | None
  # Absent for an active company, else a TIC status code such as Deregistered or LiquidationDecided (is_ceased_company_status).
  companyStatus: NotRequired[str | None]
  signatureDescription: NotRequired[str]


class RegistryAddress(TypedDict):
  street: str | None
  postalCode: str | None
  city: str | None


class LookupRegistration(TypedDict):
  fTax: bool
  vat: bool


class LookupBankAccount(TypedDict):
  type: str
  accountNumber: str
  bic: str | None


class LookupSniCode(TypedDict):
  code: str
  name: str


class LookupFiscalYear(TypedDict):
  startMonthDay: str | None
  endMonthDay: str | None


class CompanyLookupResult(TypedDict):
  """What a lookup knows about a company. `fiscalYear`, `legalEntityType` and `registrationDate` are None when the provider does not say, and
  the user then fills them in."""

  companyName: str
  isCeased: bool
  address: RegistryAddress | None
  registration: LookupRegistration
  bankAccounts: list[LookupBankAccount]
  email: str | None
  phone: str | None
  sniCodes: list[LookupSniCode]
  fiscalYear: NotRequired[LookupFiscalYear | None]
  # Bolagsverket's code: "AB", "EF", "HB", "KB" (entity_type_map).
  legalEntityType: NotRequired[str | None]
  # A millisecond epoch. Onboarding infers a first fiscal year from a registration less than 12 months old.
  registrationDate: NotRequired[int | float | None]


class CompanySearchHit(TypedDict):
  """A hit of a free-text search with the result a lookup of it would give, so picking it costs no second provider call."""

  orgNumber: str
  result: CompanyLookupResult


# Shortest free-text query the search accepts, for the client (which does not call) and the route (which answers 400).
COMPANY_SEARCH_MIN_CHARS: Final = 3


class CompanySuggestion(TypedDict):
  """A row of the search-as-you-type picker, from SCB's register. `legalEntityType` is in CompanyLookupResult's vocabulary, None when SCB's
  legal form is not one we set up. A sole trader's `orgNumber` is the owner's personnummer: the picker names the form instead of it."""

  orgNumber: str
  name: str
  city: str | None
  legalEntityType: str | None
  active: bool


# Rows the picker shows; SCB may return more.
COMPANY_SUGGEST_MAX: Final = 6


class HintRegistration(TypedDict):
  fTax: bool | None
  vat: bool | None


class RegistryHint(TypedDict):
  """What SCB knew when the provider's lookup missed: TIC does not list ideella föreningar, whose numbers Skatteverket issues. The route
  answers 404 with this beside the miss. A registration SCB does not state is None: still ask."""

  source: Literal["scb"]
  companyName: str
  # SCB's legal form in the vocabulary map_entity_type reads.
  legalEntityType: str | None
  address: RegistryAddress | None
  registration: HintRegistration


# The name an extension provides its org number lookup to core under (Extension.services): core never imports the extension.
LOOKUP_COMPANY_SERVICE: Final = "lookupCompanyByOrgNumber"

# Why the register gave no answer: not_configured (no provider, or one without credentials), rate_limited (the provider's quota or the
# lookup budget spent), timeout, registry_error (any other failure).
type RegistryUnavailableReason = Literal["not_configured", "rate_limited", "timeout", "registry_error"]
REGISTRY_UNAVAILABLE_REASONS: Final[tuple[RegistryUnavailableReason, ...]] = ("not_configured", "rate_limited", "timeout", "registry_error")


class RegistryLookupFound(TypedDict):
  status: Literal["found"]
  result: CompanyLookupResult


class RegistryLookupNotFound(TypedDict):
  status: Literal["not_found"]


class RegistryLookupUnavailable(TypedDict):
  status: Literal["unavailable"]
  reason: RegistryUnavailableReason


# What the provider's lookup answers: it never raises for the register's own failures.
type RegistryLookupOutcome = RegistryLookupFound | RegistryLookupNotFound | RegistryLookupUnavailable
