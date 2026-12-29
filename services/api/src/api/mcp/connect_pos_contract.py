"""The point-of-sale family of the Connect wire contract (packages/connect-contract/src/index.ts, "POS sales"): the operation
table with its request and response schemas.

Owner values (RULINGS 1) for webshops.api.06's connect client: mcp.package.01 owns the package and takes this module over with
the rest of the contract. An amount is a JSON number on the wire and a Decimal here.
"""

from dataclasses import dataclass
from typing import Annotated, Any, Literal

from api.common.zod import (
  OMIT,
  SafeParseResult,
  ZBool,
  ZInt,
  ZMoney,
  ZNumber,
  ZodModel,
  ZString,
  ZTrue,
  gte,
  lte,
  max_len,
  min_len,
  safe_parse,
  trim,
  zod_output,
)
from api.mcp.connect_collections_contract import CurrencyCode, HttpsUrl, IsoDay, OrgNumber, Ref64, Sha256

POS_SALES_BASE_PATH = "/api/connect/pos"

POS_MAX_RAW_CHARS = 3_000_000
"""In characters: the provider's answer for one day, verbatim. Response bodies are capped at 4.5 MB."""

type PosTenderKind = Literal["card", "swish", "cash", "gift_card", "invoice", "prepaid", "other"]
"""How a payment was made. `method` on a tender keeps the provider's own word; `kind` is what the installation maps to an
account. A provider word the service does not recognise is `other`, with an issue."""

POS_TENDER_KINDS: tuple[PosTenderKind, ...] = ("card", "swish", "cash", "gift_card", "invoice", "prepaid", "other")

type _Text64 = Annotated[ZString, max_len(64)]
type _Name200 = Annotated[ZString, trim(), min_len(1), max_len(200)]
type _Count = Annotated[ZInt, gte(0)]


class PosProviderSchema(ZodModel):
  """A POS provider as the installation shows it. Field names follow the catalogue's provider profile."""

  ref: Ref64
  displayName: Annotated[ZString, trim(), min_len(1), max_len(80)]
  legalName: _Name200 | None
  portalUrl: HttpsUrl | None
  supportUrl: HttpsUrl | None
  # How the customer asks the provider to open a venue, in Swedish; null when no request is needed.
  accessRequestSv: Annotated[ZString, max_len(4000)] | None


class PosVenueSchema(ZodModel):
  provider: PosProviderSchema
  # The provider's own, non-secret venue id.
  venueRef: Ref64
  name: _Name200
  # True when this company holds the venue now.
  connected: ZBool
  # False when another company on this key holds it.
  available: ZBool


class PosVenuesRequestSchema(ZodModel):
  orgNumber: OrgNumber


class PosVenuesResponseSchema(ZodModel):
  venues: list[PosVenueSchema]
  # Providers this key may use, so the installation can explain how to get a venue opened.
  providers: list[PosProviderSchema]
  serverTime: ZString


class PosConnectRequestSchema(ZodModel):
  provider: Ref64
  venueRef: Ref64
  orgNumber: OrgNumber


class PosConnectionSchema(ZodModel):
  # Opaque and secret-free; sent back as X-Connector-Connection. A new connect rotates it.
  connectionHandle: Annotated[ZString, min_len(16), max_len(256)]
  provider: PosProviderSchema
  venueRef: Ref64
  venueName: _Name200
  connectedAt: ZString


class PosVatGroupSchema(ZodModel):
  # In percent: a list keyed by rate, so a new rate needs no new field.
  ratePercent: Annotated[ZNumber, gte(0), lte(100)]
  net: ZMoney
  vat: ZMoney
  gross: ZMoney


class PosTenderSchema(ZodModel):
  kind: PosTenderKind
  method: _Text64
  # Money received through this tender, tips included, refunds deducted.
  amount: ZMoney
  # The tips inside `amount`.
  tips: ZMoney
  receiptCount: _Count


class PosReceiptSchema(ZodModel):
  number: _Text64
  kind: Literal["sale", "refund"]
  # As the provider states it; may carry no offset (local time at the venue).
  paidAt: _Text64 | None
  method: _Text64
  gross: ZMoney
  tips: ZMoney


class PosIssueSchema(ZodModel):
  code: Ref64
  message: Annotated[ZString, max_len(500)]


class PosSalesTotalsSchema(ZodModel):
  net: ZMoney
  vat: ZMoney
  gross: ZMoney


class PosRefundsSchema(ZodModel):
  count: _Count
  gross: ZMoney


class PosCategorySchema(ZodModel):
  name: Annotated[ZString, max_len(120)]
  quantity: ZNumber
  gross: ZMoney
  vat: ZMoney


class PosDaySchema(ZodModel):
  """One business day as the provider closed it. The service guarantees that `sales.gross` equals the sum of
  `vatGroups[].gross`, and that the sum of `tenders[].amount` equals `sales.gross + tips`."""

  businessDate: IsoDay
  currency: CurrencyCode
  # Sales of the day, tips excluded, refunds and discounts deducted.
  sales: PosSalesTotalsSchema
  vatGroups: Annotated[list[PosVatGroupSchema], max_len(20)]
  tenders: Annotated[list[PosTenderSchema], max_len(50)]
  tips: ZMoney
  # Discounts and refunds are already deducted from sales; for the report only.
  discounts: ZMoney
  refunds: PosRefundsSchema
  receiptCount: _Count
  firstReceiptNumber: _Text64 | None
  lastReceiptNumber: _Text64 | None
  firstPaidAt: _Text64 | None
  lastPaidAt: _Text64 | None
  categories: Annotated[list[PosCategorySchema], max_len(500)]
  receipts: Annotated[list[PosReceiptSchema], max_len(10_000)]
  issues: Annotated[list[PosIssueSchema], max_len(50)]


class PosDayRequestSchema(ZodModel):
  businessDate: IsoDay


class PosRawAnswerSchema(ZodModel):
  contentType: Annotated[ZString, max_len(100)]
  body: Annotated[ZString, max_len(POS_MAX_RAW_CHARS)]
  # Lower-case hex sha256 of `body` as UTF-8.
  sha256: Sha256


class PosDayResponseSchema(ZodModel):
  provider: Ref64
  venueRef: Ref64
  day: PosDaySchema
  # The provider's answer verbatim, for the installation's archive.
  raw: PosRawAnswerSchema
  fetchedAt: ZString


class PosDisconnectRequestSchema(ZodModel):
  pass


class PosDisconnectResponseSchema(ZodModel):
  disconnected: ZTrue


type PosSalesOperation = Literal["venues", "connect", "day", "disconnect"]


@dataclass(frozen=True, slots=True)
class PosSalesOperationDefinition:
  path: str
  connection: bool
  """The operation carries X-Connector-Connection."""
  request: type[ZodModel]
  response: type[ZodModel]
  method: str = "POST"


POS_SALES_OPERATIONS: dict[PosSalesOperation, PosSalesOperationDefinition] = {
  "venues": PosSalesOperationDefinition("/venues", False, PosVenuesRequestSchema, PosVenuesResponseSchema),
  "connect": PosSalesOperationDefinition("/connect", False, PosConnectRequestSchema, PosConnectionSchema),
  "day": PosSalesOperationDefinition("/day", True, PosDayRequestSchema, PosDayResponseSchema),
  "disconnect": PosSalesOperationDefinition("/disconnect", True, PosDisconnectRequestSchema, PosDisconnectResponseSchema),
}


class ConnectorErrorSchema(ZodModel):
  """connectorErrorSchema: the service's error envelope."""

  error: ZString
  code: ZString
  retryable: ZBool = OMIT
  detail: ZString | None = None
  # The provider's own code when a provider refused or failed.
  providerCode: ZString | None = None


def parse_pos_answer(operation: PosSalesOperation, answer: Any) -> SafeParseResult[Any]:
  """`POS_SALES_OPERATIONS[op].response.safeParse(json)`, the parsed answer as plain dicts."""
  parsed = safe_parse(POS_SALES_OPERATIONS[operation].response, answer)
  return SafeParseResult(success=True, data=zod_output(parsed.data)) if parsed.success else parsed
