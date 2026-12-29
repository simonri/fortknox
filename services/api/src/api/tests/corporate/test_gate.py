"""Ports of src/lib/bolaget/__tests__/gate.test.ts (5) and src/lib/bolaget/capital/__tests__/filing-year.test.ts (6)."""

from uuid import UUID

import pytest
from api.corporate.capital import filing_year
from api.corporate.gate import bolaget_gate, bolaget_hub_access
from api.models.user import User
from api.settings import settings
from api.tests.corporate.conftest import outside_the_rollout
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.mark.asyncio
class TestBolagetGate:
  @pytest.fixture(autouse=True)
  def closed(self, rollout: None, monkeypatch: pytest.MonkeyPatch) -> None:
    outside_the_rollout(monkeypatch)

  async def test_is_closed_for_a_company_in_neither_list_and_not_set_up_from_a_formation(self, session: AsyncSession, company: UUID) -> None:
    assert await bolaget_gate(session, company, "registers") == "BOLAGET_DISABLED"
    assert await bolaget_gate(session, company) == "BOLAGET_DISABLED"

  async def test_opens_the_registers_and_only_the_registers_for_a_company_the_registers_list_names(
    self, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "BOLAGET_REGISTERS_COMPANY_IDS", "*")
    assert await bolaget_gate(session, company, "registers") is None
    assert await bolaget_gate(session, company, "all") == "BOLAGET_DISABLED"
    access = await bolaget_hub_access(session, company)
    assert (access["registers"], access["money"]) == (True, False)

  async def test_still_opens_the_registers_for_a_company_set_up_from_a_formation(self, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("UPDATE companies SET bolaget_registers_enabled = true WHERE id = :c"), {"c": company})
    assert await bolaget_gate(session, company, "registers") is None
    assert await bolaget_gate(session, company, "all") == "BOLAGET_DISABLED"

  async def test_opens_everything_for_a_company_in_the_whole_rollout(self, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", str(company))
    assert await bolaget_gate(session, company, "registers") is None
    assert await bolaget_gate(session, company, "all") is None

  async def test_keeps_the_per_form_rule_no_aktiebok_for_a_form_that_keeps_none(
    self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "BOLAGET_REGISTERS_COMPANY_IDS", "*")
    sole_trader = await make_company(session, user, entity_type="enskild_firma")
    assert await bolaget_gate(session, sole_trader, "registers") == "BOLAGET_NOT_FOR_LEGAL_FORM"


def _supported(monkeypatch: pytest.MonkeyPatch, years: list[int]) -> None:
  monkeypatch.setattr(filing_year, "supported_k10_years", lambda: years)


class TestIncomeYearToFile:
  def test_is_last_year_through_january_while_ku31_and_ku20_for_it_are_due(self) -> None:
    assert filing_year.income_year_to_file("2027-01-01") == 2026
    assert filing_year.income_year_to_file("2027-01-31") == 2026

  def test_is_this_year_from_february_to_december(self) -> None:
    assert filing_year.income_year_to_file("2027-02-01") == 2027
    assert filing_year.income_year_to_file("2026-12-31") == 2026


class TestOwnerTaxOpeningYear:
  def test_opens_on_last_year_in_january(self, monkeypatch: pytest.MonkeyPatch) -> None:
    _supported(monkeypatch, [2026, 2027])
    assert filing_year.owner_tax_opening_year("2027-01-15") == 2026

  def test_opens_on_the_year_to_file_when_it_has_k10_underlag(self, monkeypatch: pytest.MonkeyPatch) -> None:
    _supported(monkeypatch, [2026])
    assert filing_year.owner_tax_opening_year("2026-06-01") == 2026
    _supported(monkeypatch, [2026, 2027])
    assert filing_year.owner_tax_opening_year("2027-03-01") == 2027

  def test_never_opens_on_a_year_without_underlag_when_an_earlier_year_has_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
    _supported(monkeypatch, [2026])
    assert filing_year.owner_tax_opening_year("2027-03-01") == 2026
    # The latest earlier year with underlag, not the first.
    _supported(monkeypatch, [2026, 2027])
    assert filing_year.owner_tax_opening_year("2029-05-02") == 2027

  def test_stays_on_the_year_to_file_when_no_earlier_year_has_underlag(self, monkeypatch: pytest.MonkeyPatch) -> None:
    _supported(monkeypatch, [2026])
    assert filing_year.owner_tax_opening_year("2026-01-20") == 2025
