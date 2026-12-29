"""The shapes of the Zettle integration (port of src/extensions/general/zettle/types.ts). A zettle_connections row is the
PostgREST-shaped dict api.bookkeeping.rows.pg_row answers. The purchase types are the Purchase API v2's JSON, in its own keys."""

from typing import NotRequired, TypedDict

MAX_BACKFILL_YEARS = 3
"""How far back an explicit backfill (POST /backfill) may reach. Zettle's Purchase API v2 documents no history limit, so this is our
own floor: far enough to cover the years anyone still books, short enough that a mistyped year cannot ask for an unbounded scan."""


class ZettleProduct(TypedDict):
  """One product line on a Zettle purchase."""

  quantity: str
  type: NotRequired[str]
  name: NotRequired[str | None]
  variantName: NotRequired[str | None]
  vatPercentage: NotRequired[float | None]
  rowTaxableAmount: NotRequired[float | None]
  """Net (excl. VAT) in minor currency units."""
  unitPrice: NotRequired[float | None]
  unitName: NotRequired[str | None]
  comment: NotRequired[str | None]


class ZettlePayment(TypedDict):
  """One payment on a Zettle purchase."""

  uuid: NotRequired[str]
  type: str
  amount: NotRequired[float]
  gratuityAmount: NotRequired[float]


class ZettleServiceCharge(TypedDict):
  """Optional purchase-level service charge (e.g. shipping)."""

  amount: float
  title: NotRequired[str | None]
  vatPercentage: NotRequired[float | None]
  quantity: NotRequired[str | None]


class ZettlePurchase(TypedDict):
  """Minimal Purchase API v2 shape consumed by the feed. Timestamps are ISO 8601 (often with +0000 offset rather than Z)."""

  purchaseUUID1: str
  purchaseNumber: NotRequired[int]
  globalPurchaseNumber: NotRequired[int]
  amount: float
  """Gross amount (incl. VAT) in minor units; negative on refunds."""
  vatAmount: NotRequired[float]
  """VAT amount in minor units."""
  currency: str
  country: NotRequired[str]
  created: NotRequired[str]
  timestamp: NotRequired[str]
  refund: NotRequired[bool]
  refunded: NotRequired[bool]
  refundsPurchaseUUID1: NotRequired[str | None]
  products: NotRequired[list[ZettleProduct]]
  payments: NotRequired[list[ZettlePayment]]
  groupedVatAmounts: NotRequired[dict[str, float] | None]
  """VAT rate percent string -> tax amount in minor units."""
  serviceCharge: NotRequired[ZettleServiceCharge | None]
  customAmountSale: NotRequired[bool]
  source: NotRequired[str]
