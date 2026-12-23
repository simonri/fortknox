"""The owner stubs the proposal preview reads, with their TS bodies, only while they are still PortStubs."""

from collections.abc import Mapping
from typing import Any

import pytest
from api.bookkeeping.booking_templates import get_template_by_id, validate_template_for_entity
from api.currency.currency_utils import is_kronor_currency
from api.invoices import rounding
from api.money import round_ore_double, to_double
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.transactions import categorize_core
from sqlalchemy import text


def categorize_context(settings: Mapping[str, Any], input_: Mapping[str, Any]) -> dict[str, Any]:
  """categorize-core.ts resolveCategorizeContext over a company's settings, as far as the preview reads it."""
  template_id = input_.get("template_id")
  template = get_template_by_id(template_id) if template_id else None
  if template_id:
    if template is None:
      return {"ok": False, "code": "TX_CATEGORIZE_INVALID_TEMPLATE", "details": {"templateId": template_id, "reason": "unknown_template"}}
    valid = validate_template_for_entity(template, settings["entity_type"])
    if not valid["valid"]:
      return {"ok": False, "code": "TX_CATEGORIZE_INVALID_TEMPLATE", "details": {"templateId": template_id, "reason": valid["error"]}}
  return {"ok": True, "context": {"entityType": settings["entity_type"], "vatRegistered": settings["vat_registered"], "template": template}}


def fake_categorize_context(monkeypatch: pytest.MonkeyPatch) -> None:
  async def resolve_categorize_context(session: Any, company_id: Any, input_: Mapping[str, Any]) -> dict[str, Any]:
    row = (await session.execute(text("SELECT entity_type, vat_registered FROM company_settings WHERE company_id = :c"), {"c": company_id})).mappings().one()
    return categorize_context(row, input_)

  fake_if_stubbed(monkeypatch, categorize_core, "resolve_categorize_context", resolve_categorize_context)


def _has_ore_to_round(document: Mapping[str, Any]) -> bool:
  """bookkeeping/invoice-rounding.ts hasOreToRound."""
  total = document.get("total")
  if not is_kronor_currency(document.get("currency")) or total is None:
    return False
  try:
    value = float(total) if isinstance(total, str) else to_double(total)
  except ValueError:
    return False
  return not round_ore_double(value).is_integer()


def fake_has_ore_to_round(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, rounding, "has_ore_to_round", _has_ore_to_round)
