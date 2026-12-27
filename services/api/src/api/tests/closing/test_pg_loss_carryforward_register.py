"""Ports of src/lib/bokslut/loss-carryforward/__tests__/register.test.ts and proposal.test.ts: the underskottsregister over a company
in Postgres, and what the app proposes for a year. The TS mocked the queries; here the rows are real and INK2 is planted.

Not ported: 'fails open while the table does not exist yet' (Fortknox migrates before the code is live, DECISIONS closing.api.08
part 2)."""

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.closing.loss_carryforward import get_loss_carryforward, list_loss_carryforwards, load_register_deficit, save_loss_carryforward
from api.closing.loss_carryforward_proposal import propose_loss_carryforward
from api.common.logger import create_logger
from api.settings import settings
from api.tax.ink2 import engine as ink2_engine
from api.tests.fixtures.pg import Seeded, insert_document, insert_fiscal_period, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

Y2025 = {"name": "2025", "period_start": "2025-01-01", "period_end": "2025-12-31"}


class Register:
  """An aktiebolag the switch opens, with 2025 and 2026."""

  def __init__(self, session: AsyncSession, seed: Seeded, y2025: UUID) -> None:
    self.session, self.seed = session, seed
    self.y2025, self.y2026 = str(y2025), str(seed.fiscal_period_id)
    self.ctx = OperationContext(session=session, company_id=seed.company_id, user_id=seed.user_id, log=create_logger("test"))

  async def save(self, *, dry_run: bool = False, **stated: Any) -> OperationOutcome:
    """2026, its 1 000 000 read from the slutskattebesked, unless stated otherwise."""
    year = {"fiscal_period_id": self.y2026, "brought_forward": 1_000_000, "source": "tax_assessment", "result_before_deficit": 100_000}
    return await save_loss_carryforward(self.ctx, year | stated, dry_run=dry_run)

  async def store(self, **stated: Any) -> dict[str, Any]:
    outcome = await self.save(**stated)
    assert outcome.ok
    return outcome.data

  async def refusal(self, **stated: Any) -> tuple[str | None, Any]:
    outcome = await self.save(**stated)
    assert not outcome.ok
    assert await self.count() == 0
    return outcome.code, outcome.details

  async def years(self) -> list[dict[str, Any]]:
    outcome = await list_loss_carryforwards(self.ctx)
    assert outcome.ok
    return outcome.data["tax_loss_carryforwards"]

  async def count(self) -> int:
    return int(await scalar(self.session, "SELECT count(*) FROM tax_loss_carryforwards WHERE company_id = :c", c=self.seed.company_id))

  async def notice(self, **columns: Any) -> str:
    values = {"decision_date": date(2026, 8, 15), "fiscal_period_id": UUID(self.y2025), "company_id": self.seed.company_id, "archived_at": None} | columns
    row = await self.session.execute(
      text("""
        INSERT INTO tax_assessment_notices (company_id, fiscal_period_id, decision_type, decision_date, payment_due_date, archived_at)
        VALUES (:company_id, :fiscal_period_id, 'final', :decision_date, DATE '2026-11-12', :archived_at) RETURNING id
      """),
      values,
    )
    return str(row.scalar_one())


@pytest_asyncio.fixture
async def register(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Register:
  seed = await seed_company(session)
  monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", str(seed.company_id))
  y2025 = await insert_fiscal_period(session, seed.user_id, seed.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
  return Register(session, seed, y2025)


def assert_year(view: Mapping[str, Any], **expected: Any) -> None:
  assert {name: view[name] for name in expected} == expected


def codes(view: Mapping[str, Any]) -> list[tuple[str, Any]]:
  return [(warning["code"], warning.get("amount")) for warning in view["warnings"]]


class TestTheRegisterGate:
  async def test_refuses_a_company_the_switch_leaves_out(self, register: Register, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", str(uuid4()))
    refused = OperationOutcome(ok=False, code="LOSS_CARRYFORWARD_UNAVAILABLE")
    assert await list_loss_carryforwards(register.ctx) == refused
    assert await get_loss_carryforward(register.ctx, str(uuid4())) == refused
    assert await register.refusal() == (refused.code, None)
    assert await propose_loss_carryforward(register.ctx, register.y2026) == refused

  async def test_refuses_a_form_that_does_not_file_ink2(self, register: Register) -> None:
    await register.session.execute(text("UPDATE companies SET entity_type = 'enskild_firma' WHERE id = :c"), {"c": register.seed.company_id})
    assert await list_loss_carryforwards(register.ctx) == OperationOutcome(ok=False, code="LOSS_CARRYFORWARD_FORM_UNSUPPORTED")


class TestListLossCarryforwards:
  async def test_reads_the_years_oldest_first_and_checks_each_against_the_one_before_it(self, register: Register) -> None:
    await register.store(brought_forward=250_000)
    await register.store(fiscal_period_id=register.y2025, brought_forward=0, result_before_deficit=-300_000, source="manual")
    first, second = await register.years()
    assert_year(first, fiscal_year=2025, fiscal_period=Y2025, brought_forward=0, carried_forward=300_000, warnings=[])
    assert_year(second, fiscal_year=2026, brought_forward=250_000, deductible=250_000, taxable_result=-150_000, carried_forward=150_000)
    # 2025 carried 300 000 forward, 2026 brings 250 000: said, never changed.
    assert codes(second) == [("brought_forward_differs", 300_000)]
    assert second["warnings"][0]["message_sv"].startswith("Underskottet från föregående år skiljer sig")

  async def test_says_when_an_earlier_year_changed_after_a_year_was_saved(self, register: Register) -> None:
    """Added in the port: the pool of the koncernbidragsspärr is 2025's 4.14 c."""
    change = {"date": "2025-03-01", "amount_block": False, "group_block": True}
    y2025 = {"fiscal_period_id": register.y2025, "brought_forward": 500_000, "ownership_change": change}
    await register.store(**y2025, result_before_deficit=100_000)
    await register.store(brought_forward=400_000, result_before_deficit=50_000)
    assert codes((await register.years())[1]) == []
    await register.store(**y2025, result_before_deficit=300_000)
    # 200 000 is still spärrat, 50 000 of it deducted: 200 000 of new deficit and 150 000 waiting.
    assert codes((await register.years())[1]) == [("brought_forward_differs", 200_000), ("recompute_differs", 350_000)]


class TestGetLossCarryforward:
  async def test_answers_not_found_for_an_id_the_company_does_not_have(self, register: Register) -> None:
    await register.store()
    for id_ in ("nope", str(uuid4())):
      assert await get_loss_carryforward(register.ctx, id_) == OperationOutcome(ok=False, code="LOSS_CARRYFORWARD_NOT_FOUND")

  async def test_answers_the_year_as_the_list_shows_it(self, register: Register) -> None:
    """Added in the port."""
    saved = await register.store()
    outcome = await get_loss_carryforward(register.ctx, saved["tax_loss_carryforward_id"])
    assert (outcome.ok, [outcome.data]) == (True, await register.years())


class TestSaveLossCarryforward:
  async def test_answers_fiscal_period_not_found_for_another_companys_period(self, register: Register) -> None:
    other = str((await seed_company(register.session)).fiscal_period_id)
    assert await register.refusal(fiscal_period_id=other) == ("FISCAL_PERIOD_NOT_FOUND", {"fiscal_period_id": other})

  async def test_refuses_an_ownership_change_outside_the_year_and_reductions_above_4_14_a(self, register: Register) -> None:
    outside = {"date": "2025-12-31", "amount_block": True, "group_block": False}
    assert await register.refusal(ownership_change=outside) == ("LOSS_CARRYFORWARD_CHANGE_OUTSIDE_YEAR", {"field": "ownership_change.date"})
    exceeds = await register.refusal(amount_block_reduction=900_000, group_block_reduction=200_000)
    assert exceeds == ("LOSS_CARRYFORWARD_REDUCTIONS_EXCEED", {"field": "amount_block_reduction"})
    # Added in the port: a koncernbidragsspärr that ends before its own change year.
    ended = {"date": "2026-06-01", "amount_block": False, "group_block": True, "group_block_last_year": 2025}
    assert await register.refusal(ownership_change=ended) == (
      "LOSS_CARRYFORWARD_BLOCK_END_BEFORE_CHANGE",
      {"field": "ownership_change.group_block_last_year"},
    )

  async def test_refuses_a_document_of_another_company(self, register: Register) -> None:
    other = await seed_company(register.session)
    document_id = str(await insert_document(register.session, other, None))
    assert await register.refusal(document_id=document_id) == ("LOSS_CARRYFORWARD_LINK_NOT_FOUND", {"field": "document_id"})
    notice_id = await register.notice(company_id=other.company_id, fiscal_period_id=other.fiscal_period_id)
    refused = await register.refusal(tax_assessment_notice_id=notice_id)
    assert refused == ("LOSS_CARRYFORWARD_LINK_NOT_FOUND", {"field": "tax_assessment_notice_id"})

  async def test_computes_the_beloppssparr_on_a_dry_run_and_writes_nothing(self, register: Register) -> None:
    change = {"date": "2026-06-01", "amount_block": True, "acquisition_cost": 250_000, "capital_contributions": 50_000, "group_block": True}
    outcome = await register.save(ownership_change=change, dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert_year(
      outcome.preview,
      tax_loss_carryforward_id=None,
      amount_block_reduction=400_000,
      # Year of change with a koncernbidragsspärr and no koncernbidrag received: the cap is the whole result.
      group_block_reduction=500_000,
      deductible=100_000,
      carried_forward=500_000,
      ownership_change={
        "date": "2026-06-01",
        "source": "manual",
        "amount_block": True,
        "acquisition_cost": 250_000,
        "capital_contributions": 50_000,
        "amount_block_limit": 600_000,
        "group_block": True,
        "group_block_last_year": 2031,
      },
    )
    assert await register.count() == 0

  async def test_stores_the_computed_year_in_its_own_name_and_answers_the_saved_row(self, register: Register) -> None:
    outcome = await register.save()
    assert (outcome.ok, outcome.created) == (True, True)
    assert_year(outcome.data, carried_forward=900_000, amount_block_reduction=0, amount_block_manual=False, ownership_change=None, warnings=[])
    stored = (
      await register.session.execute(
        text("SELECT id::text, brought_forward, carried_forward, ownership_change_source, updated_by FROM tax_loss_carryforwards WHERE company_id = :c"),
        {"c": register.seed.company_id},
      )
    ).one()
    assert tuple(stored) == (outcome.data["tax_loss_carryforward_id"], 1_000_000, 900_000, None, register.seed.user_id)

  async def test_replaces_the_year_it_already_holds_with_everything_stated(self, register: Register) -> None:
    """Added in the port: one row per fiscal year, a dry run of it naming the row."""
    first = await register.store()
    preview = await register.save(brought_forward=5, dry_run=True)
    assert preview.preview["tax_loss_carryforward_id"] == first["tax_loss_carryforward_id"]
    links = {
      "document_id": str(await insert_document(register.session, register.seed, None)),
      "tax_assessment_notice_id": await register.notice(),
    }
    change = {"date": "2026-06-01", "amount_block": True, "acquisition_cost": 100_000, "group_block": False}
    outcome = await register.save(note="  Enligt beslut ", ownership_change=change, amount_block_reduction=650_000.5, **links)
    assert outcome.created is False
    assert_year(
      outcome.data,
      **links,
      tax_loss_carryforward_id=first["tax_loss_carryforward_id"],
      note="Enligt beslut",
      amount_block_reduction=Decimal("650000.5"),
      amount_block_manual=True,
      deductible=Decimal("349999.5"),
      carried_forward=Decimal("249999.5"),
    )
    assert codes(outcome.data) == [("amount_block_manual_differs", None)]
    assert await register.years() == [outcome.data]

  async def test_continues_an_earlier_koncernbidragssparr_with_the_pool_the_previous_year_kept_back(self, register: Register) -> None:
    await register.store(
      fiscal_period_id=register.y2025,
      brought_forward=500_000,
      result_before_deficit=400_000,
      group_contributions_received=300_000,
      ownership_change={"date": "2025-03-01", "amount_block": False, "group_block": True},
    )
    year = {"brought_forward": 400_000, "source": "computed", "result_before_deficit": 150_000, "group_contributions_received": 100_000}
    outcome = await register.save(**year, dry_run=True)
    # Ceiling 150 000 - 100 000 = 50 000 of the 400 000 pool: 350 000 waits.
    assert_year(
      outcome.preview, group_block_active=True, group_block_reduction=350_000, deductible=50_000, taxable_result=100_000, carried_forward=350_000, warnings=[]
    )

  async def test_computes_no_koncernbidragssparr_past_its_window_or_across_a_gap(self, register: Register) -> None:
    """Added in the port."""
    y2023 = await insert_fiscal_period(
      register.session, register.seed.user_id, register.seed.company_id, name="2023", period_start=date(2023, 1, 1), period_end=date(2023, 12, 31)
    )
    change = {"date": "2023-03-01", "amount_block": False, "group_block": True}
    blocked = {"fiscal_period_id": str(y2023), "brought_forward": 500_000, "result_before_deficit": 0}
    await register.store(**blocked, ownership_change=change)
    assert codes((await register.save(dry_run=True)).preview) == [("group_block_missing_pool", None)]
    await register.store(**blocked, ownership_change=change | {"group_block_last_year": 2025})
    assert_year((await register.save(dry_run=True)).preview, group_block_active=False, warnings=[])


class TestLoadRegisterDeficit:
  async def test_raises_on_a_failed_read_instead_of_falling_back_silently(self, register: Register) -> None:
    await register.session.execute(text("ALTER TABLE tax_loss_carryforwards RENAME COLUMN source TO source_away"))
    with pytest.raises(DBAPIError):
      await load_register_deficit(register.session, register.seed.company_id, register.y2026)

  async def test_answers_the_deduction_net_of_the_sparrar(self, register: Register) -> None:
    assert await load_register_deficit(register.session, register.seed.company_id, register.y2026) is None
    saved = await register.store(brought_forward=100_000, amount_block_reduction=20_000, group_block_reduction=5000.5, source="computed")
    assert await load_register_deficit(register.session, register.seed.company_id, register.y2026) == {
      "taxLossCarryforwardId": saved["tax_loss_carryforward_id"],
      "broughtForward": 100_000,
      "amountBlockReduction": 20_000,
      "groupBlockReduction": Decimal("5000.5"),
      "deductible": Decimal("74999.5"),
      "source": "computed",
    }


class TestProposeLossCarryforward:
  @pytest.fixture
  def ink2(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, Decimal]]:
    """INK2S by fiscal period; the engine cannot produce a year that is not here."""
    declared: dict[str, dict[str, Decimal]] = {}

    async def generate(_session: Any, _company_id: Any, fiscal_period_id: Any) -> dict[str, Any]:
      if str(fiscal_period_id) not in declared:
        raise RuntimeError("Fiscal period not found")
      return {"ink2s": {"7670": Decimal(0), "7770": Decimal(0), "7763": Decimal(0)} | declared[str(fiscal_period_id)]}

    monkeypatch.setattr(ink2_engine, "generate_ink2_declaration", generate)
    return declared

  async def test_offers_the_previous_years_ink2_underskott_and_slutskattebesked_and_this_years_result_before_the_deduction(
    self, register: Register, ink2: dict[str, dict[str, Decimal]]
  ) -> None:
    ink2[register.y2025] = {"7770": Decimal(180_000)}
    ink2[register.y2026] = {"7670": Decimal(20_000), "7763": Decimal(180_000)}
    await register.notice(decision_date=date(2026, 7, 1))
    notice_id = await register.notice()
    await register.notice(decision_date=date(2026, 9, 1), archived_at=date(2026, 9, 2))

    outcome = await propose_loss_carryforward(register.ctx, register.y2026)
    year_before = {"fiscal_period_id": register.y2025, "fiscal_period_name": "2025"}
    assert outcome.ok
    assert outcome.data["fiscal_period"]["id"] == register.y2026
    assert outcome.data["previous_fiscal_period"] == {"id": register.y2025, **Y2025}
    assert outcome.data["existing"] is None
    assert outcome.data["candidates"] == [
      {"source": "ink2_history", "amount": 180_000, **year_before},
      {"source": "tax_assessment", "amount": None, **year_before, "tax_assessment_notice_id": notice_id, "decision_date": "2026-08-15"},
    ]
    # 4.15 20 000 with 4.14 a 180 000 added back.
    assert outcome.data["result_before_deficit"] == 200_000

  async def test_offers_what_the_register_carries_forward_first(self, register: Register, ink2: dict[str, dict[str, Decimal]]) -> None:
    """Added in the port."""
    ink2[register.y2025] = {"7770": Decimal(180_000)}
    await register.store(fiscal_period_id=register.y2025, brought_forward=0, result_before_deficit=-175_000)
    held = await register.store()
    outcome = await propose_loss_carryforward(register.ctx, register.y2026)
    assert [(candidate["source"], candidate["amount"]) for candidate in outcome.data["candidates"]] == [("computed", 175_000), ("ink2_history", 180_000)]
    assert outcome.data["existing"] == held | {"warnings": outcome.data["existing"]["warnings"]}

  async def test_leaves_out_a_figure_the_ink2_engine_cannot_produce_and_logs_why(
    self, register: Register, ink2: dict[str, dict[str, Decimal]], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    logged: list[Any] = []
    monkeypatch.setattr(type(register.ctx.log), "warn", lambda _self, message, *args: logged.append((message, *args)))
    outcome = await propose_loss_carryforward(register.ctx, register.y2025)
    assert outcome.ok
    assert_year(outcome.data, previous_fiscal_period=None, candidates=[], result_before_deficit=None)
    assert logged == [("loss-carryforward: INK2 figures unavailable", {"fiscalPeriodId": register.y2025, "error": "Fiscal period not found"})]

  async def test_answers_fiscal_period_not_found_for_a_period_the_company_does_not_have(self, register: Register) -> None:
    for id_ in ("nope", str(uuid4())):
      assert await propose_loss_carryforward(register.ctx, id_) == OperationOutcome(ok=False, code="FISCAL_PERIOD_NOT_FOUND", details={"fiscal_period_id": id_})
