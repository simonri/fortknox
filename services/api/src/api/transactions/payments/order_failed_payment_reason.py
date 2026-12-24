"""Why a bank payment did not go through, in words (port of src/lib/payments/orders/failed-payment-reason.ts): the bank's reason as
Betalningar shows it (bank_payments.provider_<code>), else what happened and the bank's code. One rule for the Att göra row and the
mail (in Swedish)."""

from collections.abc import Mapping
from typing import Literal, Protocol


class BankPaymentsTranslator(Protocol):
  """A translator scoped to the bank_payments namespace."""

  def __call__(self, key: str, values: Mapping[str, str] | None = None) -> str: ...

  def has(self, key: str) -> bool: ...


def failed_payment_reason_text(t: BankPaymentsTranslator, status: Literal["rejected", "failed"], code: str | None) -> str:
  if code and t.has(f"provider_{code}"):
    return t(f"provider_{code}")
  plain = t("failed_reason_rejected" if status == "rejected" else "failed_reason_failed")
  return t("failed_reason_code", {"reason": plain, "code": code}) if code else plain
