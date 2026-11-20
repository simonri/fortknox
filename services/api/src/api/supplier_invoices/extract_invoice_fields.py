"""Port of src/extensions/general/invoice-inbox/lib/extract-invoice-fields.ts (purchasing.api.03): so far only
emptyResult, ported early by purchasing.api.01 for the inbox sweep. The extraction itself lands with purchasing.api.03.
"""

from typing import Any


def empty_result() -> dict[str, Any]:
  """extract-invoice-fields.ts emptyResult: the extraction skeleton with every field unread."""
  return {
    "documentKind": None,
    "merchantCategory": None,
    "legibility": None,
    "purchaseTime": None,
    "payment": None,
    "supplier": {
      "name": None,
      "orgNumber": None,
      "vatNumber": None,
      "address": None,
      "bankgiro": None,
      "plusgiro": None,
      "iban": None,
      "bic": None,
    },
    "invoice": {
      "invoiceNumber": None,
      "invoiceDate": None,
      "dueDate": None,
      "paymentReference": None,
      "currency": "SEK",
      "servicePeriodStart": None,
      "servicePeriodEnd": None,
      "creditedInvoiceNumber": None,
    },
    "lineItems": [],
    "totals": {"subtotal": None, "vatAmount": None, "total": None, "roundingAmount": None},
    "vatBreakdown": [],
    "prominentAmounts": [],
    "confidence": 0,
  }
