"""Owner stubs the booking-template builder calls, faked with their TS bodies only while they are still PortStubs
(fake_while_stubbed), so these tests run the real ports once ledger lands."""

from typing import Any

import pytest
from api.accounts import service as currency
from api.money import js_round2, to_double
from api.tests.ledger.owner_fakes import default_rate_for_vat_treatment, fake_if_stubbed, resolve_vat_treatment_ruta
from api.tests.tenancy.conftest import fake_while_stubbed
from api.vat import service as vat


def resolve_sek_amount(amount: Any, amount_sek: Any, currency_code: str | None, exchange_rate: Any) -> Any:
  """currency-utils.ts resolveSekAmount: resolveSekAmountOrNull (SEK as given, else amount_sek öre-rounded, else
  amount * a positive rate öre-rounded, in doubles), falling back to the amount itself."""
  if not currency_code or currency_code == "SEK":
    return amount
  if amount_sek is not None:
    return js_round2(amount_sek)
  if exchange_rate is not None and to_double(exchange_rate) > 0:
    return js_round2(to_double(amount) * to_double(exchange_rate))
  return amount


def fake_currency_owner_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_while_stubbed(monkeypatch, currency, "resolve_sek_amount", resolve_sek_amount, 1, None, "SEK", None)


def fake_vat_treatment_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
  """vat's account-vat-treatment.ts helpers (vat.api.01), which read a configured momskod for the reverse-charge basis."""
  fake_if_stubbed(monkeypatch, vat, "is_account_vat_treatment", lambda value: isinstance(value, str) and value in vat.ACCOUNT_VAT_TREATMENTS)
  fake_if_stubbed(monkeypatch, vat, "resolve_vat_treatment_ruta", resolve_vat_treatment_ruta)
  fake_if_stubbed(monkeypatch, vat, "default_rate_for_vat_treatment", default_rate_for_vat_treatment)
