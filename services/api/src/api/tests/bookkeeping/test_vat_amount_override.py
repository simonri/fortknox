"""lib/bookkeeping/__tests__/vat-amount-override.test.ts: applyVatAmountOverride replaces the rate-based VAT line with
the underlag's moms, scaled to SEK by the gross's own ratio, and refuses what it cannot override. Ledger's
resolveSekAmount is faked with its TS body while it is a PortStub."""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.vat_amount_override import apply_vat_amount_override
from api.tests.bookkeeping.booking_template_fakes import fake_currency_owner_stubs
from api.tests.fixtures.accounted_rows import make_transaction


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_currency_owner_stubs(monkeypatch)


def expense_result() -> dict[str, Any]:
  return {
    "rule": None,
    "debit_account": "5020",
    "credit_account": "1930",
    "risk_level": "LOW",
    "confidence": 1,
    "requires_review": False,
    "default_private": False,
    "description": "El & Uppvärmning",
    "vat_lines": [{"account_number": "2641", "debit_amount": Decimal("246.19"), "credit_amount": Decimal(0), "description": "Ingående moms 25%"}],
  }


def test_replaces_the_input_vat_line_with_the_documents_moms() -> None:
  tx = make_transaction(amount=-1230.97, currency="SEK", amount_sek=None, exchange_rate=None)
  out = apply_vat_amount_override(expense_result(), tx, "standard_25", 200)
  assert out["vat_lines"] == [{"account_number": "2641", "debit_amount": 200, "credit_amount": 0, "description": "Ingående moms (enligt underlag)"}]


def test_scales_a_foreign_currency_moms_by_the_gross_s_own_sek_ratio() -> None:
  tx = make_transaction(amount=-100, currency="EUR", amount_sek=-1100, exchange_rate=11)
  out = apply_vat_amount_override(expense_result(), tx, "standard_25", 20)
  assert out["vat_lines"][0]["debit_amount"] == 220


def test_refuses_treatments_without_a_rate_non_positive_amounts_and_impossible_amounts() -> None:
  tx = make_transaction(amount=-1230.97, currency="SEK", amount_sek=None, exchange_rate=None)
  with pytest.raises(RuntimeError, match="reverse_charge"):
    apply_vat_amount_override(expense_result(), tx, "reverse_charge", 10)
  with pytest.raises(RuntimeError, match="positive"):
    apply_vat_amount_override(expense_result(), tx, "standard_25", 0)
  with pytest.raises(RuntimeError, match="exceeds"):
    apply_vat_amount_override(expense_result(), tx, "standard_25", 400)


def test_accepts_the_exact_ceiling_25_percent_of_the_net_and_refuses_one_ore_above_it() -> None:
  tx = make_transaction(amount=-1230.97, currency="SEK", amount_sek=None, exchange_rate=None)
  assert apply_vat_amount_override(expense_result(), tx, "standard_25", 246.19)["vat_lines"][0]["debit_amount"] == Decimal("246.19")
  with pytest.raises(RuntimeError, match="exceeds"):
    apply_vat_amount_override(expense_result(), tx, "standard_25", 246.2)


def test_refuses_when_the_booking_has_no_vat_line_to_replace() -> None:
  tx = make_transaction(amount=-100, currency="SEK", amount_sek=None, exchange_rate=None)
  with pytest.raises(RuntimeError, match="none"):
    apply_vat_amount_override({**expense_result(), "vat_lines": []}, tx, "standard_25", 10)
