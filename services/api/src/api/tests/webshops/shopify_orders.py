"""Shopify orders as the Admin API answers them (the builders of order-sync.test.ts)."""

from typing import Any

from api.shopify.types import ShopifyLineItem, ShopifyMoneyBag, ShopifyOrder, ShopifyRefund, ShopifyShippingLine, ShopifyTaxLine

PRODUCT = "Produkt A"


def money(amount: str, currency: str = "SEK") -> ShopifyMoneyBag:
  return {"shopMoney": {"amount": amount, "currencyCode": currency}}


def tax_line(rate: float | None, amount: str) -> ShopifyTaxLine:
  return {"ratePercentage": rate, "priceSet": money(amount)}


def line_item(name: str, quantity: int, total: str, *tax_lines: ShopifyTaxLine) -> ShopifyLineItem:
  return {"name": name, "quantity": quantity, "discountedTotalSet": money(total), "taxLines": list(tax_lines), "requiresShipping": True}


def digital_line(name: str, total: str, *tax_lines: ShopifyTaxLine) -> ShopifyLineItem:
  """A digital product or service line: the variant needs no shipping."""
  return {**line_item(name, 1, total, *tax_lines), "requiresShipping": False}


def unflagged_line(name: str, total: str) -> ShopifyLineItem:
  line = digital_line(name, total)
  del line["requiresShipping"]
  return line


def shipping_line(title: str | None, price: str, *tax_lines: ShopifyTaxLine) -> ShopifyShippingLine:
  return {"title": title, "discountedPriceSet": money(price), "taxLines": list(tax_lines)}


def conn(*nodes: Any, more: bool = False) -> Any:
  return {"pageInfo": {"hasNextPage": more}, "nodes": list(nodes)}


def make_order(**overrides: Any) -> ShopifyOrder:
  """Tax-inclusive Swedish store, 1250 kr gross at 25% VAT (1000 net + 250 moms), one physical product line covering the whole
  total, shipped to a Swedish address and billed to a Danish one."""
  order: dict[str, Any] = {
    "legacyResourceId": "1042",
    "name": "#1042",
    "test": False,
    "createdAt": "2026-08-01T09:00:00Z",
    "processedAt": "2026-08-01T09:04:30Z",
    "updatedAt": "2026-08-01T09:05:00Z",
    "displayFinancialStatus": "PAID",
    "cancelledAt": None,
    "paymentGatewayNames": ["Klarna"],
    "taxesIncluded": True,
    "totalPriceSet": money("1250.00"),
    "taxLines": [tax_line(25, "250.00")],
    "shippingAddress": {"countryCodeV2": "SE"},
    "billingAddress": {"countryCodeV2": "DK"},
    "lineItems": conn(line_item(PRODUCT, 2, "1250.00", tax_line(25, "250.00"))),
    "shippingLines": conn(),
    "refunds": [],
    **overrides,
  }
  return order  # type: ignore[return-value]


def make_refund(**overrides: Any) -> ShopifyRefund:
  return {"legacyResourceId": "77", "createdAt": "2026-08-03T10:00:00Z", "totalRefundedSet": money("250.00"), **overrides}  # type: ignore[typeddict-item]
