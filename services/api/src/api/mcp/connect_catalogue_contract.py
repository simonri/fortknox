"""The provider catalogue of the Connect wire contract (packages/connect-contract/src/index.ts, "Catalogue") and the delivery
family's start operations.

Owner values (RULINGS 1) for invoicing.api.16's collections catalogue and gates: mcp.package.01 owns the package and takes this
module over with the rest of the contract. Pinned to the TS's own fixture by tests/invoicing/test_collections_availability.py.
"""

from collections.abc import Mapping
from typing import Annotated, Any, Literal

from api.common.zod import SafeParseResult, ZBool, ZInt, ZMoney, ZodModel, ZString, gt, gte, max_len, min_len, safe_parse, trim, zod_output
from api.mcp.connect_collections_contract import CountryCode, CurrencyCode, HttpsUrl

CATALOGUE_PATH = "/api/connect/catalogue"

CATALOGUE_OPERATIONS: dict[Literal["list"], Any] = {"list": {"method": "GET", "path": "", "company": False}}
"""Method, path under CATALOGUE_PATH and whether the company header is required: key-wide, no body."""

DELIVERY_START_OPERATIONS: tuple[str, ...] = ("methods", "send")
"""The delivery operations that begin new work."""


class ProviderProfileSchema(ZodModel):
  # Stable opaque slug; the installation stores it on its connection.
  ref: Annotated[ZString, trim(), min_len(1), max_len(64)]
  displayName: Annotated[ZString, trim(), min_len(1), max_len(80)]
  legalName: Annotated[ZString, trim(), min_len(1), max_len(200)]
  orgNumber: Annotated[ZString, max_len(32)] | None
  country: CountryCode
  termsUrl: HttpsUrl | None
  # The terms version shown BEFORE onboarding; the consent records it.
  termsVersion: Annotated[ZString, max_len(64)] | None
  privacyUrl: HttpsUrl | None
  dpaUrl: HttpsUrl | None
  dpaVersion: Annotated[ZString, max_len(64)] | None
  # The provider's own portal; null hides the link.
  portalUrl: HttpsUrl | None
  supportUrl: HttpsUrl | None
  # Term and notice period, in Swedish, shown at activation.
  termsSummarySv: Annotated[ZString, max_len(2000)] | None
  # Who keeps which fees, and the fees on direct payments, in Swedish.
  feeSummarySv: Annotated[ZString, max_len(2000)] | None


class CollectionsFeaturesSchema(ZodModel):
  startSteps: list[Literal["reminder", "collection"]]
  # Days after handover during which a withdrawal costs nothing; null = unknown, so the installation always warns.
  withdrawFreeDays: Annotated[ZInt, gte(0)] | None
  currencies: list[CurrencyCode]
  debtorCountries: list[CountryCode]
  privateDebtors: ZBool
  minimumAmount: Annotated[ZMoney, gte(0)] | None
  # Whether the settlement document is a valid VAT invoice for the fees the provider withholds.
  settlementIsVatInvoice: ZBool
  # Whether the provider supports the call behind `approve_step`.
  stepApprovalAction: ZBool


class DeliveryFeaturesSchema(ZodModel):
  methods: list[Literal["post", "kivra", "einvoice_bank"]]
  # creditor = the installation's own PDF and payment details; agency = the provider's.
  payeeModes: list[Literal["creditor", "agency"]]
  followUp: Literal["never", "optional", "always"]
  maxDocumentChars: Annotated[ZInt, gt(0)]


CATALOGUE_FEATURE_SCHEMAS: dict[str, type[ZodModel]] = {"collections": CollectionsFeaturesSchema, "delivery": DeliveryFeaturesSchema}
"""The schema for an entry's `features`, per capability."""


class CatalogueEntrySchema(ZodModel):
  # A newer service may list capabilities the caller does not know.
  capability: Annotated[ZString, trim(), min_len(1), max_len(64)]
  provider: ProviderProfileSchema
  # Parsed per capability by the caller (CATALOGUE_FEATURE_SCHEMAS).
  features: dict[str, Any]


class CatalogueResponseSchema(ZodModel):
  entries: list[CatalogueEntrySchema]
  serverTime: ZString


def _parsed(result: SafeParseResult[Any]) -> SafeParseResult[Any]:
  return SafeParseResult(success=True, data=zod_output(result.data)) if result.success else result


def safe_parse_catalogue_response(body: Any) -> SafeParseResult[Any]:
  return _parsed(safe_parse(CatalogueResponseSchema, body))


def safe_parse_features(capability: str, features: Mapping[str, Any]) -> SafeParseResult[Any]:
  return _parsed(safe_parse(CATALOGUE_FEATURE_SCHEMAS[capability], features))
