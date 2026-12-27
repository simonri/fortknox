"""What the bokslutsdispositioner tests plant: the company and the reads Accounted's tests mock."""

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.closing import asset_building_tax, bolagsskatt, deferred_tax, development_fund, overavskrivningar, tax_adjustments
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_fiscal_period, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

type Row = dict[str, Any]


async def books_company(
  session: AsyncSession, period_start: str, period_end: str, entity_type: str = "aktiebolag", *, framework: str = "k2"
) -> tuple[UUID, UUID, str]:
  """(user id, company id, fiscal period id)."""
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, entity_type=entity_type)
  await insert_company_member(session, company_id, user_id)
  await session.execute(text("UPDATE companies SET accounting_framework = :f WHERE id = :c"), {"f": framework, "c": company_id})
  await session.execute(
    text("INSERT INTO company_settings (company_id, user_id, company_name, entity_type) VALUES (:c, :u, 'Testbolaget', :e)"),
    {"c": company_id, "u": user_id, "e": entity_type},
  )
  start, end = date.fromisoformat(period_start), date.fromisoformat(period_end)
  period_id = await insert_fiscal_period(session, user_id, company_id, period_start=start, period_end=end, name=f"Räkenskapsår {end.year}")
  return user_id, company_id, str(period_id)


def snapshot(**overrides: Any) -> Row:
  return {"items": [], "nonDeductibleExpenses": Decimal(0), "nonTaxableIncome": Decimal(0), "deficitCarryforward": Decimal(0), **overrides}


def year_result(amount: str | int) -> Row:
  return {"beforeDispositions": Decimal(amount), "beforeTax": Decimal(amount)}


def excess(status: str = "not_applicable", proposal: Mapping[str, Any] | None = None) -> Row:
  signed = proposal["signedAmount"] if proposal else 0
  return {"status": status, "proposal": proposal, "currentReserve": 0, "currentPeriodChange": 0, "targetReserve": signed, "maximumSignedChange": signed}


class Planted:
  """What the mocked reads answer, by name."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self._monkeypatch = monkeypatch
    self.answers: Row = {}
    self.calls: dict[str, int] = {}

  def plant(self, module: Any, name: str, answer: Any) -> None:
    self.answers[name] = answer

    async def fake(*_: Any, **__: Any) -> Any:
      self.calls[name] = self.calls.get(name, 0) + 1
      return self.answers[name]

    self._monkeypatch.setattr(module, name, fake)


def plant_reads(monkeypatch: pytest.MonkeyPatch, *, deferred: bool = True) -> Planted:
  """A K2 aktiebolag's year with no adjustments, no buildings, no inventory and no fund; `deferred=False` leaves the uppskjuten
  skatt to its own code."""
  planted = Planted(monkeypatch)
  planted.plant(bolagsskatt, "read_year_result", year_result(0))
  planted.plant(tax_adjustments, "load_tax_adjustment_snapshot", snapshot())
  planted.plant(asset_building_tax, "load_building_tax_adjustment", {"net": Decimal(0), "lines": [], "warnings": []})
  planted.plant(overavskrivningar, "calculate_overavskrivningar", excess())
  planted.plant(development_fund, "build_development_fund_proposal", None)
  if deferred:
    planted.plant(deferred_tax, "build_deferred_tax_proposal", None)
  return planted
