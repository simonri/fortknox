"""One POS day in the contract's model, as Connect answers it (the `day()` helpers of Accounted's pos-sales tests)."""

from typing import Any


def vat_group(rate: float, net: float, vat: float) -> dict[str, Any]:
  return {"ratePercent": rate, "net": net, "vat": vat, "gross": net + vat}


def tender(kind: str, amount: float, *, method: str | None = None, tips: float = 0, receipts: int = 1) -> dict[str, Any]:
  return {"kind": kind, "method": method or kind, "amount": amount, "tips": tips, "receiptCount": receipts}


def totals(net: float, vat: float) -> dict[str, Any]:
  return {"net": net, "vat": vat, "gross": net + vat}


def pos_day(**overrides: Any) -> dict[str, Any]:
  return {
    "businessDate": "2026-09-30",
    "currency": "SEK",
    "sales": totals(100, 12),
    "vatGroups": [vat_group(12, 100, 12)],
    "tenders": [tender("card", 112)],
    "tips": 0,
    "discounts": 0,
    "refunds": {"count": 0, "gross": 0},
    "receiptCount": 1,
    "firstReceiptNumber": "1001",
    "lastReceiptNumber": "1001",
    "firstPaidAt": None,
    "lastPaidAt": None,
    "categories": [],
    "receipts": [],
    "issues": [],
    **overrides,
  }


def restaurant_day(**overrides: Any) -> dict[str, Any]:
  """The swedish-cash-register worked example, with Swish on the 1686 clearing account instead of straight to 1930."""
  return pos_day(
    **{
      "businessDate": "2026-09-11",
      "sales": totals(34000, 5070),
      "vatGroups": [vat_group(25, 9000, 2250), vat_group(12, 22000, 2640), vat_group(6, 3000, 180)],
      "tenders": [tender("card", 28000, receipts=160), tender("swish", 6000, receipts=40), tender("cash", 5070, receipts=12)],
      "receiptCount": 212,
      "lastReceiptNumber": "1212",
      **overrides,
    }
  )
