"""Port of src/lib/bokslut/__tests__/ne-declaration-inputs.test.ts (7 cases): the stored rows and periods are Postgres', last
year's preview is planted as the TS mocked it."""

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any, cast
from uuid import UUID

import pytest
import pytest_asyncio
from api.closing import ne_declaration_inputs
from api.closing.enskild_firma.declaration_preview import EfDeclarationPreview
from api.closing.ne_declaration_inputs import (
  EfDeclarationNotApplicableError,
  NeDeclarationInputsSchema,
  carried_inputs,
  load_ne_declaration_inputs,
  save_ne_declaration_inputs,
)
from api.common.zod import parse, zod_output
from api.tests.closing.dispositions_books import books_company
from api.tests.fixtures.pg import insert_fiscal_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

RUTOR = {"R12": 300_000, "R29": 300_000, "R32": 20_000, "R33": 320_000, "R34": 50_000, "R35": 270_000, "R36": 30_000, "R37": 0, "R40": 55_000, "R43": 58_750}


def preview(**overrides: Any) -> EfDeclarationPreview:
  return cast(
    EfDeclarationPreview,
    {
      "bookedSurplus": 300_000,
      "items": [],
      "pfondFonder": [
        {"cohort_year": 2018, "balance": Decimal(20_000), "latest_return_year": 2024, "status": "mandatory"},
        {"cohort_year": 2021, "balance": Decimal(15_000), "latest_return_year": 2027, "status": "optional"},
      ],
      "rutor": RUTOR,
      "ovrigaUppgifter": [{"faltkod": "8011", "label": "Sparat fördelningsbelopp", "amount": 4_000}],
      "warnings": [],
      **overrides,
    },
  )


class Firm:
  def __init__(self, session: AsyncSession, user_id: UUID, company_id: UUID, last_year: UUID, this_year: UUID) -> None:
    self.session, self.user_id, self.company_id, self.last_year, self.this_year = session, user_id, company_id, last_year, this_year

  async def store(self, period_id: UUID, inputs: str) -> None:
    await self.session.execute(
      text("INSERT INTO ne_declaration_inputs (company_id, fiscal_period_id, inputs, updated_by) VALUES (:c, :p, CAST(:i AS jsonb), :u)"),
      {"c": self.company_id, "p": period_id, "i": inputs, "u": self.user_id},
    )

  async def load(self) -> Mapping[str, Any]:
    return await load_ne_declaration_inputs(self.session, self.company_id, str(self.this_year))


@pytest_asyncio.fixture
async def firm(session: AsyncSession) -> Firm:
  user_id, company_id, last_year = await books_company(session, "2024-01-01", "2024-12-31", "enskild_firma")
  this_year = await insert_fiscal_period(session, user_id, company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
  return Firm(session, user_id, company_id, UUID(last_year), this_year)


@pytest.fixture(autouse=True)
def previews(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, Any, Any]]:
  """The previews asked for: (company, period, inputs)."""
  asked: list[tuple[Any, Any, Any]] = []

  async def compute(_session: Any, company_id: Any, period_id: Any, inputs: Any) -> EfDeclarationPreview:
    asked.append((company_id, period_id, inputs))
    return preview()

  monkeypatch.setattr(ne_declaration_inputs, "compute_ef_declaration_preview", compute)
  return asked


class TestCarriedInputs:
  async def test_takes_r40_from_last_years_r43_the_funds_that_stay_plus_last_years_avsattning_the_expansionsfond_and_8011(self) -> None:
    previous = {"category": "full", "expansionsfondExistingBalance": Decimal(100_000), "priorYearActualCharged": 61_000, "kapitalunderlag": 400_000}
    assert carried_inputs(previous, preview(), 2024) == {
      "category": "full",
      "priorYearSchablonavdrag": 58_750,
      "pfondExistingFonder": [{"cohort_year": 2021, "balance": 15_000}, {"cohort_year": 2024, "balance": 50_000}],
      "expansionsfondExistingBalance": 130_000,
      "sparatFordelningsbelopp": 4_000,
    }

  async def test_carries_nothing_that_last_year_did_not_have_and_never_r41_or_a_kapitalunderlag(self) -> None:
    carried = carried_inputs({}, preview(pfondFonder=[], rutor={**RUTOR, "R34": 0, "R36": 0, "R43": 0}, ovrigaUppgifter=[]), 2024)
    assert carried == {}
    assert zod_output(parse(NeDeclarationInputsSchema, carried)) == {}


class TestLoad:
  async def test_returns_this_years_saved_row(self, firm: Firm, previews: list[Any]) -> None:
    await firm.store(firm.this_year, '{"category": "pensioner", "kapitalunderlag": 1000}')
    assert await firm.load() == {"inputs": {"category": "pensioner", "kapitalunderlag": 1_000}, "source": "saved"}
    assert previews == []

  async def test_treats_a_stored_value_that_no_longer_fits_the_schema_as_not_entered(self, firm: Firm) -> None:
    await firm.store(firm.this_year, '{"category": "retired"}')
    assert await firm.load() == {"inputs": {}, "source": "saved"}

  async def test_carries_last_years_saved_inputs_through_last_years_preview_when_nothing_is_saved(self, firm: Firm, previews: list[Any]) -> None:
    await firm.store(firm.last_year, '{"category": "full"}')
    loaded = await firm.load()
    assert loaded["source"] == "carried"
    assert loaded["carriedFrom"] == {"fiscalPeriodId": str(firm.last_year), "name": "Räkenskapsår 2024"}
    assert loaded["inputs"]["priorYearSchablonavdrag"] == 58_750
    assert previews == [(firm.company_id, str(firm.last_year), {"category": "full", "entityType": "enskild_firma"})]

  async def test_has_nothing_when_neither_year_is_saved(self, firm: Firm) -> None:
    assert await firm.load() == {"inputs": {}, "source": "none"}

  async def test_carries_from_the_year_just_before_never_an_earlier_one(self, session: AsyncSession, firm: Firm) -> None:
    next_year = await insert_fiscal_period(session, firm.user_id, firm.company_id, period_start=date(2026, 1, 1), period_end=date(2026, 12, 31), name="2026")
    await firm.store(firm.this_year, '{"category": "full"}')
    loaded = await load_ne_declaration_inputs(session, firm.company_id, next_year)
    assert loaded.get("carriedFrom") == {"fiscalPeriodId": str(firm.this_year), "name": "2025"}

  async def test_has_nothing_in_the_first_year(self, session: AsyncSession, firm: Firm) -> None:
    assert await load_ne_declaration_inputs(session, firm.company_id, firm.last_year) == {"inputs": {}, "source": "none"}

  async def test_refuses_a_form_that_does_not_file_ne_bilagan(self, session: AsyncSession) -> None:
    user_id, company_id, period_id = await books_company(session, "2025-01-01", "2025-12-31", "aktiebolag")
    with pytest.raises(EfDeclarationNotApplicableError):
      await load_ne_declaration_inputs(session, company_id, period_id)
    with pytest.raises(EfDeclarationNotApplicableError):
      await save_ne_declaration_inputs(session, company_id, period_id, user_id, {})


class TestSave:
  async def test_replaces_the_years_inputs_which_the_next_load_answers(self, session: AsyncSession, firm: Firm) -> None:
    for inputs in ({"category": "full", "kapitalunderlag": Decimal("400000.5")}, {"pfondExistingFonder": [{"cohort_year": 2021, "balance": Decimal(15_000)}]}):
      saved = await save_ne_declaration_inputs(session, firm.company_id, str(firm.this_year), firm.user_id, inputs)
      assert saved == {"inputs": inputs, "source": "saved"}
      assert await firm.load() == saved
