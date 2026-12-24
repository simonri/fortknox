"""What a signing's BankID is for at the bank, the states a signing takes, and the provider's words kept for people (port of
src/lib/payments/orders/types.ts; its event log is order_events, its rows are the models PaymentOrder, PaymentOrderBatch and
PaymentOrderEvent)."""

from collections.abc import Mapping, Sequence
from typing import Any, Literal

from api.common.js_error import js_slice
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.transactions.payments.initiation_provider import PaymentProviderError, SigningTarget

type PaymentOrderBatchStatus = Literal["created", "awaiting_signature", "awaiting_second_signer", "signed", "rejected", "cancelled", "failed"]
"""payment_order_batches.status: where one BankID signing stands."""

_LONG_DIGIT_RUN = js_re(r"\d[\d\s-]{4,}\d")
_WHITESPACE_RUN = js_re(r"\s+")


def provider_product(order: Mapping[str, Any]) -> str:
  """The payment product the bank holds the order's payment under."""
  product = order["provider_payment_product"]
  return "domestic" if product is None else product


def signing_target_of(batch: Mapping[str, Any], orders: Sequence[Mapping[str, Any]]) -> SigningTarget | None:
  """signingTargetOf: a signing's basket, or its one payment. None before either exists."""
  if batch["signing_target"] == "basket":
    return {"kind": "basket", "providerBasketId": batch["provider_batch_id"]} if batch["provider_batch_id"] else None
  order = orders[0] if orders else None
  if order is None or not order["provider_payment_id"]:
    return None
  return {"kind": "payment", "providerPaymentId": order["provider_payment_id"], "product": provider_product(order)}


def sanitized_provider_message(error: object) -> str | None:
  """sanitizedProviderMessage: the text kept on an order for people: the provider's own words, short, with long digit runs (account
  numbers, personnummer) masked. Anything that is not a provider failure (a database or programming error) keeps no text at all."""
  if not isinstance(error, PaymentProviderError):
    return None
  words = js_trim(_WHITESPACE_RUN.sub(" ", _LONG_DIGIT_RUN.sub("***", str(error))))
  return js_slice(words, 200) if words else None
