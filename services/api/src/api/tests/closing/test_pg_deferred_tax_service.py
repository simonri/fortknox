"""The year's uppskjuten skatt over real framework, period and input rows (src/lib/bokslut/tax-provision/__tests__/
deferred-tax.test.ts, its 7 cases of buildDeferredTaxProposal). Saving the inputs, the posting and the movements, which Accounted
tested only through its routes, are covered here at the service. The trial balance is planted until the reports module's lands."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.engine import reverse_entry
from api.bookkeeping.service import DeferredTaxAlreadyPostedError
from api.closing import deferred_tax as service
from api.closing.deferred_tax import DeferredTaxNotApplicableError
from api.reports import service as reports
from api.tests.bookkeeping.engine_api05 import insert_accounts
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.fixtures.pg import insert_fiscal_period, scalar
from api.tests.integrity.test_pg_k3_transition import Company, company, depreciated_building, run
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LOSS: dict[str, Any] = {"loss_recognised": True, "loss_reason": "Ny storkund", "manual_items": []}
NOTHING: dict[str, Any] = {"loss_recognised": False, "loss_reason": None, "manual_items": []}
WARRANTY: dict[str, Any] = {"label": "Garanti", "nature": "liability", "carrying_amount": Decimal("40000.55"), "tax_value": Decimal(0)}


class Books:
  """An aktiebolag with 2025 under K2 and 2026 under K3."""

  def __init__(self, session: AsyncSession, seed: Company) -> None:
    self.session, self.company_id, self.user_id = session, seed.company_id, seed.user_id
    self.seed, self.k2_year, self.year = seed, str(seed.previous_period_id), str(seed.fiscal_period_id)
    self.trial_balance: list[dict[str, Any]] = []

  def holds(self, account: str, *, debit: int = 0, credit: int = 0, opening_debit: int = 0, opening_credit: int = 0) -> None:
    sides = {"closing_debit": debit, "closing_credit": credit, "opening_debit": opening_debit, "opening_credit": opening_credit}
    self.trial_balance.append({"account_number": account, **{side: Decimal(amount) for side, amount in sides.items()}})

  async def save(self, stated: dict[str, Any], year: str | None = None, **options: Any) -> dict[str, Any]:
    return await service.save_deferred_tax_assessment(self.session, self.company_id, self.user_id, year or self.year, stated, **options)

  async def build(self, deficit: int, year: str | None = None) -> dict[str, Any] | None:
    return await service.build_deferred_tax_proposal(self.session, self.company_id, year or self.year, {"closingDeficit": Decimal(deficit)})

  async def proposed(self, deficit: int) -> tuple[Any, dict[str, Any]]:
    built = await self.build(deficit)
    assert built is not None
    return built["proposal"], built["snapshot"]

  async def post(self, deficit: int, year: str | None = None) -> Any:
    period = {"id": year or self.year, "period_end": "2026-12-31"}
    return await service.post_deferred_tax(self.session, self.company_id, self.user_id, period, {"closingDeficit": Decimal(deficit)})

  async def movements(self, year: str | None = None) -> dict[str, Any]:
    return await service.deferred_tax_movements(self.session, self.company_id, year or self.year)


@pytest_asyncio.fixture
async def books(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Books:
  fake_engine_owner_stubs(monkeypatch)
  seed = await company(session)
  await insert_accounts(session, seed.company_id, seed.user_id, "1370", "2240", "8940")
  books = Books(session, seed)

  async def trial_balance(*_: Any, closing_entry: str) -> dict[str, Any]:
    assert closing_entry == "include"
    return {"rows": books.trial_balance}

  monkeypatch.setattr(reports, "generate_trial_balance", trial_balance)
  return books


def booked(lines: list[Any]) -> list[tuple[str, Any, Any]]:
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in lines]


class TestProposal:
  async def test_proposes_nothing_in_a_k2_year_whose_next_year_is_k3_and_still_proposes_in_the_k3_year(self, books: Books) -> None:
    # The company column is the latest year's framework: the open K2 year before it gets no deferred tax, and its inputs are refused.
    assert await scalar(books.session, "SELECT accounting_framework FROM companies WHERE id = :c", c=books.company_id) == "k3"
    assert await books.build(100_000, books.k2_year) is None
    with pytest.raises(DeferredTaxNotApplicableError):
      await books.save(NOTHING, books.k2_year)
    await books.save(LOSS)
    proposal, _ = await books.proposed(100_000)
    assert proposal["kind"] == "uppskjuten_skatt_kap29"

  async def test_proposes_nothing_in_a_k2_company(self, books: Books) -> None:
    await run(books.session, "UPDATE companies SET accounting_framework = 'k2' WHERE id = :c", c=books.company_id)
    await run(books.session, "UPDATE fiscal_period_frameworks SET framework = 'k2' WHERE company_id = :c", c=books.company_id)
    assert await books.build(100_000) is None
    with pytest.raises(DeferredTaxNotApplicableError):
      await books.post(100_000)

  async def test_proposes_the_change_from_what_the_ledger_holds_to_the_computed_deferred_tax(self, books: Books) -> None:
    await books.save(LOSS)
    books.holds("1370", debit=10_000)
    proposal, snapshot = await books.proposed(100_000)
    assert {key: snapshot[key] for key in ("opening", "closing", "change", "closingDeficit", "rate")} == {
      "opening": -10_000,
      "closing": -20_600,
      "change": -10_600,
      "closingDeficit": 100_000,
      "rate": Decimal("0.206"),
    }
    assert (proposal["kind"], proposal["amount"], proposal["signedAmount"]) == ("uppskjuten_skatt_kap29", 10_600, -10_600)
    assert booked(proposal["lines"]) == [("8940", 0, 10_600), ("1370", 10_600, 0)]

  async def test_answers_the_snapshot_without_a_proposal_when_nothing_changes(self, books: Books) -> None:
    proposal, snapshot = await books.proposed(0)
    assert proposal is None
    assert (snapshot["items"], snapshot["change"], snapshot["needsInputs"], snapshot["assessment"]) == ([], 0, False, NOTHING)

  async def test_proposes_nothing_while_the_ledger_holds_deferred_tax_and_the_year_has_no_saved_inputs(self, books: Books) -> None:
    # An SIE import or a voucher booked by hand left it there: the closing would be zero and "Bokför" would reverse the whole balance.
    books.holds("2240", credit=50_000)
    proposal, snapshot = await books.proposed(0)
    assert proposal is None
    assert (snapshot["needsInputs"], snapshot["opening"], snapshot["closing"], snapshot["change"]) == (True, 50_000, 0, -50_000)
    assert await books.post(0) is None

  async def test_holds_a_recognised_loss_asset_too_even_with_a_deficit_the_loss_would_cover(self, books: Books) -> None:
    books.holds("1370", debit=20_600)
    proposal, snapshot = await books.proposed(100_000)
    assert (proposal, snapshot["needsInputs"]) == (None, True)

  async def test_proposes_again_once_the_inputs_are_saved_even_when_they_bring_the_balance_down(self, books: Books) -> None:
    await books.save(NOTHING)
    books.holds("2240", credit=50_000)
    proposal, snapshot = await books.proposed(0)
    assert snapshot["needsInputs"] is False
    assert (proposal["amount"], proposal["signedAmount"]) == (50_000, -50_000)

  async def test_takes_the_registers_buildings_at_the_balansdag(self, books: Books) -> None:
    building = await depreciated_building(books.session, books.seed)
    await run(books.session, "UPDATE assets SET tax_depreciation_rate = 2.2, tax_depreciation_from = '2016-01-01' WHERE id = :a", a=building)
    _, snapshot = await books.proposed(0)
    [item] = snapshot["items"]
    # Its 2026 depreciation is not posted, so the books stand still while the tax plan runs a year.
    assert (item["kind"], item["carrying_amount"], item["tax_value"], item["deferred_tax"]) == ("building", 880_000, 758_000, 25_132)


class TestInputs:
  async def test_nothing_is_stated_until_the_user_saves(self, books: Books) -> None:
    assert await service.load_deferred_tax_assessment(books.session, books.company_id, books.year) == NOTHING

  async def test_saves_and_replaces_the_years_inputs(self, books: Books) -> None:
    saved = await books.save({"loss_recognised": True, "loss_reason": "  Ny storkund ", "manual_items": [WARRANTY]})
    assert saved == {"loss_recognised": True, "loss_reason": "Ny storkund", "manual_items": [WARRANTY]}
    assert await service.load_deferred_tax_assessment(books.session, books.company_id, books.year) == saved
    assert await books.save({"loss_recognised": False, "loss_reason": " ", "manual_items": []}) == NOTHING
    rows = "SELECT count(*) FROM deferred_tax_assessments WHERE company_id = :c AND updated_by = :u"
    assert await scalar(books.session, rows, c=books.company_id, u=books.user_id) == 1

  async def test_a_dry_run_checks_and_writes_nothing(self, books: Books) -> None:
    assert await books.save({"loss_recognised": True, "loss_reason": " Ny storkund ", "manual_items": []}, dry_run=True) == LOSS
    assert await scalar(books.session, "SELECT count(*) FROM deferred_tax_assessments") == 0
    with pytest.raises(DeferredTaxNotApplicableError):
      await books.save(LOSS, books.k2_year, dry_run=True)

  async def test_refuses_a_year_it_cannot_find_and_a_locked_one(self, books: Books) -> None:
    async def refusal(year: str) -> Any:
      with pytest.raises(Exception, match="iscal period") as refused:
        await books.save(LOSS, year)
      return getattr(refused.value, "code", None)

    assert await refusal(str(uuid4())) == "PERIOD_NOT_FOUND"
    assert await refusal("2026") == "PERIOD_NOT_FOUND"
    await run(books.session, "UPDATE fiscal_periods SET locked_at = now() WHERE id = :p", p=books.year)
    assert await refusal(books.year) == "PERIOD_LOCKED"

  async def test_reads_differences_that_no_longer_parse_as_none(self, books: Books) -> None:
    await books.save(LOSS)
    await run(books.session, "UPDATE deferred_tax_assessments SET manual_items = '[{\"label\": \"\"}]'")
    assert await service.load_deferred_tax_assessment(books.session, books.company_id, books.year) == LOSS


class TestPosting:
  async def test_posts_the_voucher_with_the_items_it_was_computed_from(self, books: Books) -> None:
    await books.save({**LOSS, "manual_items": [WARRANTY]})
    entry = await books.post(100_000)
    assert (entry["status"], entry["source_type"], entry["entry_date"]) == ("posted", "year_end", "2026-12-31")
    assert entry["description"] == "Bokslutsdisposition: Uppskjuten skatt"
    tax = 28_840.11
    assert booked(entry["lines"]) == [("8940", 0, tax), ("1370", tax, 0)]
    movements = await books.movements()
    assert movements["byKind"] == [
      {"kind": "loss_carryforward", "opening": 0, "closing": -20_600},
      {"kind": "manual", "opening": 0, "closing": Decimal("-8240.11")},
    ]

  async def test_posts_nothing_when_nothing_changes_and_refuses_a_second_posting_while_the_first_stands(self, books: Books) -> None:
    assert await books.post(0) is None
    await books.save(LOSS)
    entry = await books.post(100_000)
    books.holds("1370", debit=20_600)
    assert await books.post(100_000) is None
    with pytest.raises(DeferredTaxAlreadyPostedError):
      await books.post(200_000)
    # A storno takes its items out of the movements.
    await reverse_entry(books.session, books.company_id, books.user_id, entry["id"])
    assert (await books.movements())["byKind"] == []


class TestMovements:
  async def test_reads_2240_and_1370_from_the_ledger(self, books: Books) -> None:
    books.holds("2240", credit=30_000, opening_credit=50_000)
    books.holds("1370", debit=500)
    assert await books.movements() == {
      "liability": {"opening": 50_000, "change": -20_000, "closing": 30_000},
      "asset": {"opening": 0, "change": 500, "closing": 500},
      "byKind": [],
    }

  async def test_a_year_with_nothing_posted_keeps_the_latest_earlier_years_items(self, books: Books) -> None:
    await books.save(LOSS)
    await books.post(100_000)
    start, end = date(2027, 1, 1), date(2027, 12, 31)
    year = await insert_fiscal_period(books.session, books.user_id, books.company_id, period_start=start, period_end=end, name="2027")
    assert (await books.movements(str(year)))["byKind"] == [{"kind": "loss_carryforward", "opening": -20_600, "closing": -20_600}]
