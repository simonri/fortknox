"""Asset rows as api.closing.repository reads them, for the pure tests of a building's tax plan and carrying amount."""

from decimal import Decimal
from typing import Any

type Row = dict[str, Any]


def building(**overrides: Any) -> Row:
  return {
    "id": "b-1",
    "name": "Kontorshus",
    "category": "building",
    "acquisition_date": "2020-01-01",
    "acquisition_cost": Decimal(1_000_000),
    "opening_accumulated_depreciation": Decimal(0),
    "disposed_at": None,
    "k3_components": None,
    "components": [],
    "value_adjustments": [],
    "tax_depreciation_rate": Decimal(2),
    "tax_depreciation_from": None,
    "tax_primary_allowance": False,
    "tax_plan_applies_from": None,
  } | overrides


def component(id_: str, cost: int, life: int | None = 600, **overrides: Any) -> Row:
  return {
    "id": id_,
    "name": id_,
    "cost": Decimal(cost),
    "useful_life_months": life,
    "salvage_value": Decimal(0),
    "acquisition_date": "2020-01-01",
    "depreciation_start_date": None,
    "opening_accumulated_depreciation": Decimal(0),
    "opening_depreciation_date": None,
    "derecognised_at": None,
    "sort_order": 0,
    "created_at": "2020-01-01T00:00:00Z",
  } | overrides


def impairment(amount: int, day: str, component_id: str | None = None) -> Row:
  return {
    "component_id": component_id,
    "kind": "impairment",
    "adjustment_date": day,
    "amount": Decimal(amount),
    "accumulated_account": "1118",
    "journal_entry": {"status": "posted"},
  }
