"""src/lib/inkorg/__tests__/portal-service.test.ts (documents.api.07): the supplier a portal is saved for.

portalSupplierOf reads purchasing's key fold (receipt-hunt/company-portals.ts portalKeyFor) and parties' vendor marks,
both stubs until their owners land. While they are, the cases run against fakes: the key fold as the TS writes it, and
the one mark these cases name (Telia). Once an owner ports its half, the case runs the real code with no edit.
"""

import re
import unicodedata
from typing import Any

import pytest
from api.documents import inkorg_missing, portal_service
from api.documents.core_receipt_matcher import normalize_for_match
from api.documents.portal_service import portal_supplier_of
from api.expenses.receipt_hunt.company_portals import MAX_PORTAL_VENDOR_LENGTH
from api.tests.documents.conftest import fake_while_stubbed

_PAYMENT_WORDS = {
  "swish", "betalning", "betalningar", "payment", "payments", "kort", "kortbetalning", "kortkop", "inbetalning", "utbetalning",
  "insattning", "uttag", "transfer", "overforing", "bankgiro", "plusgiro", "giro", "bg", "pg", "faktura", "fakturor", "avgift",
  "avgifter", "fee", "fees", "internet", "via", "mobil",
}  # fmt: skip


def _portal_key_for(descriptor: str | None) -> str | None:
  """portalKeyFor as company-portals.ts writes it."""
  text = (descriptor or "").strip()
  if not text:
    return None
  key = normalize_for_match(text)
  if len(key) < 3 or not any(unicodedata.category(ch).startswith("L") for ch in key):
    return None
  if all(word in _PAYMENT_WORDS for word in key.split(" ")):
    return None
  return key


def _vendor_key_for(text: str | None) -> str | None:
  return "telia" if text and re.search(r"\btelia\b", text, re.IGNORECASE) else None


def _vendor_look(key: str) -> dict[str, Any] | None:
  return {"title": "Telia"} if key == "telia" else None


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_while_stubbed(monkeypatch, portal_service, "portal_key_for", _portal_key_for)
  fake_while_stubbed(monkeypatch, portal_service, "vendor_look", _vendor_look)
  fake_while_stubbed(monkeypatch, inkorg_missing, "vendor_key_for", _vendor_key_for)
  fake_while_stubbed(monkeypatch, inkorg_missing, "vendor_look", _vendor_look)


def row(description: str | None, merchant_name: str | None = None) -> dict[str, Any]:
  return {"description": description, "merchant_name": merchant_name}


class TestPortalSupplierOf:
  def test_keys_the_same_supplier_on_every_row_autogiro_included(self) -> None:
    assert portal_supplier_of(row("TELIA SVERIGE AB")) == {"key": "telia sverige", "vendor": "Telia"}
    assert portal_supplier_of(row("TELIA SVERIGE AB AUTOGIRO")) == {"key": "telia sverige", "vendor": "Telia"}

  def test_names_it_by_the_vendors_own_title_when_its_mark_is_known_else_by_the_row_without_legal_form_rail_or_card_token(self) -> None:
    assert (portal_supplier_of(row("TELIA SVERIGE AB", "Telia Sverige AB")) or {}).get("vendor") == "Telia"
    assert (portal_supplier_of(row("ELLEVIO AB AUTOGIRO")) or {}).get("vendor") == "Ellevio"
    assert (portal_supplier_of(row("PAPPERSSLADAN K3667")) or {}).get("vendor") == "Papperssladan"
    assert (portal_supplier_of(row("HYRA KONTOR OKTOBER")) or {}).get("vendor") == "Hyra Kontor Oktober"

  def test_keeps_the_name_short_enough_for_the_view_key(self) -> None:
    # The owner value copied from company-portals.ts (RULINGS 1), pinned to the TS.
    assert MAX_PORTAL_VENDOR_LENGTH == 80
    supplier = portal_supplier_of(row("A" * 120))
    assert supplier is not None and len(supplier["vendor"]) <= 80

  def test_saves_nothing_for_salary_tax_a_row_that_names_nobody_or_no_text_at_all(self) -> None:
    assert portal_supplier_of(row("Lön Juli Jakob")) is None
    assert portal_supplier_of(row("Skatt lön Juni BG 0000050501055")) is None
    assert portal_supplier_of(row("INTERNET BET 4")) is None
    assert portal_supplier_of(row(None, "  ")) is None
    assert portal_supplier_of(row("AB")) is None
