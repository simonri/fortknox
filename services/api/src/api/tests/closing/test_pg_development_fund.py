"""Fond för utvecklingsutgifter, ÅRL 4 kap. 2 § andra stycket and 8 §, K3 18.3A (src/lib/bokslut/__tests__/development-fund.test.ts):
the fund follows the company's own development (the register's assets marked own_development), not everything on 1010-1019. The
year's capitalisations go to it; it comes back ONLY with the year's depreciation, write-down and disposal of marked assets.
Nothing is proposed while the register cannot say what the fund stands for.

The year, its framework and the company's model are real rows; the reads Accounted mocked are planted, and the last case reads
a real register."""

import re
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.closing import development_fund
from api.closing.development_fund import build_development_fund_proposal, development_fund_figures, development_fund_lines
from api.reports import service as reports
from api.tests.assets.pg_assets import run
from api.tests.closing.dispositions_books import Planted
from api.tests.integrity.test_pg_development_expenditure_model import insert_intangible, k3_company, k3_next_year
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

type Row = dict[str, Any]


def figures(opening: int, carrying: int, capitalised: int, fund: int) -> development_fund.DevelopmentFundFigures:
  return development_fund_figures(
    opening_carrying=Decimal(opening), carrying_amount=Decimal(carrying), capitalised=Decimal(capitalised), opening_fund=Decimal(fund)
  )


def booked(lines: list[Row]) -> list[tuple[str, Decimal, Decimal]]:
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in lines]


class TestFigures:
  def test_moves_a_years_capitalisation_to_the_fund(self) -> None:
    moved = figures(0, 100_000, 100_000, 0)
    assert (moved["writtenOff"], moved["toFund"], moved["fromFund"], moved["excess"]) == (0, 100_000, 0, 0)

  def test_moves_exactly_the_years_write_offs_back_and_shows_both_gross_when_both_happen(self) -> None:
    # 100 000 at the start, 20 000 written off this year, 50 000 new.
    moved = figures(100_000, 130_000, 50_000, 100_000)
    assert (moved["writtenOff"], moved["toFund"], moved["fromFund"], moved["excess"]) == (20_000, 50_000, 20_000, 0)
    assert booked(development_fund_lines(moved, "2091")) == [("2091", 50_000, 0), ("2089", 0, 50_000), ("2089", 20_000, 0), ("2091", 0, 20_000)]

  def test_catches_a_fund_up_that_earlier_years_never_set(self) -> None:
    moved = figures(240_000, 240_000, 0, 0)
    assert (moved["toFund"], moved["fromFund"]) == (240_000, 0)

  def test_never_releases_what_the_fund_held_beyond_the_own_development(self) -> None:
    moved = figures(0, 0, 0, 400_000)
    assert (moved["toFund"], moved["fromFund"], moved["excess"]) == (0, 0, 400_000)


def account(number: str, *, opening: float = 0, closing: float = 0) -> Row:
  """Debits positive."""
  sides = {"opening": Decimal(str(opening)), "closing": Decimal(str(closing))}
  row: Row = {"account_number": number}
  for side, amount in sides.items():
    row |= {f"{side}_debit": max(amount, Decimal(0)), f"{side}_credit": max(-amount, Decimal(0))}
  return row


def asset(**overrides: Any) -> Row:
  return {
    "id": "a-1",
    "name": "Plattform",
    "category": "immaterial",
    "acquisition_date": "2024-03-01",
    "acquisition_cost": Decimal(100_000),
    "bas_asset_account": "1010",
    "disposed_at": None,
    "own_development": True,
    "components": [],
    "k3_components": None,
  } | overrides


class Books(Planted):
  """A K3 aktiebolag's 2026 with the reads Accounted's tests mock."""

  def __init__(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, company_id: UUID, period_id: UUID) -> None:
    super().__init__(monkeypatch)
    self.session, self.company_id, self.period_id = session, company_id, period_id
    self.carrying: dict[str, dict[str, int]] = {}
    self.trial_balance()
    self.plant(development_fund, "list_assets", [])
    self.plant(development_fund, "propose_annual_postings", {"items": []})

    async def carrying_at(_: Any, __: Any, assets: list[Row], day: str) -> dict[str, Decimal]:
      return {row["id"]: Decimal(self.carrying[day].get(row["id"], 0)) for row in assets}

    monkeypatch.setattr(development_fund, "load_carrying_amounts_at", carrying_at)

  def trial_balance(self, *rows: Row) -> None:
    self.plant(reports, "generate_trial_balance", {"rows": list(rows)})

  def register(self, held: Row, at_opening: int, at_close: int) -> None:
    self.plant(development_fund, "list_assets", [held])
    self.carrying = {"2025-12-31": {held["id"]: at_opening}, "2026-12-31": {held["id"]: at_close}}

  async def build(self, form: Any = "aktiebolag") -> Row | None:
    return await build_development_fund_proposal(self.session, self.company_id, str(self.period_id), form)

  async def held_back(self, words: str) -> None:
    built = await self.build()
    assert built is not None
    assert built["proposal"] is None
    assert re.search(words, built["warning"])

  async def proposed(self) -> Row:
    built = await self.build()
    assert built is not None
    return built


async def choose_model(session: AsyncSession, company_id: UUID, model: str) -> None:
  await run(session, "UPDATE companies SET development_expenditure_model = :m WHERE id = :c", m=model, c=company_id)


@pytest_asyncio.fixture
async def books(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Books:
  seed = await k3_company(session)
  await choose_model(session, seed.company_id, "capitalise")
  return Books(session, monkeypatch, seed.company_id, seed.fiscal_period_id)


CAPITALISED = account("1010", closing=100_000)
DEPRECIATED = (account("1010", opening=300_000, closing=300_000), account("1019", opening=-60_000, closing=-80_000))


@pytest.mark.asyncio
class TestProposal:
  async def test_does_not_apply_to_a_form_without_a_fund_or_a_k2_year(self, books: Books) -> None:
    books.trial_balance(account("2089", opening=-50_000, closing=-50_000))
    assert await books.build("enskild_firma") is None
    await run(books.session, "UPDATE fiscal_period_frameworks SET framework = 'k2' WHERE fiscal_period_id = :p", p=books.period_id)
    assert await books.build() is None

  async def test_does_not_apply_to_a_k2_year_whose_next_year_is_k3(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    # K2 forbids capitalising own development, so there is nothing for a fund to follow.
    seed, _ = await k3_next_year(session)
    await choose_model(session, seed.company_id, "capitalise")
    books = Books(session, monkeypatch, seed.company_id, seed.fiscal_period_id)
    books.trial_balance(account("2089", opening=-50_000, closing=-50_000))
    assert await books.build() is None

  async def test_does_not_apply_with_nothing_on_1010_to_1019_and_no_fund(self, books: Books) -> None:
    books.trial_balance(account("1930", closing=5_000))
    assert await books.build() is None

  async def test_proposes_no_release_for_a_fund_whose_1010_to_1019_the_register_does_not_hold(self, books: Books) -> None:
    books.trial_balance(
      account("1010", opening=4_447_558.33, closing=4_447_558.33),
      account("2089", opening=-4_063_818.82, closing=-4_063_818.82),
    )
    await books.held_back(r"(?s)anläggningsregistret förklarar 0 kr.*markera det egna utvecklingsarbetet")

  async def test_proposes_no_release_while_an_asset_is_not_marked_as_own_development(self, books: Books) -> None:
    books.trial_balance(*DEPRECIATED, account("2089", opening=-240_000, closing=-240_000))
    books.register(asset(id="old", name="Kundportal", own_development=False), 240_000, 220_000)
    await books.held_back(r"inte är markerade som eget utvecklingsarbete: Kundportal.*markera den som eget utvecklingsarbete")

  async def test_proposes_no_release_for_a_fund_with_no_own_development_in_the_register_at_all(self, books: Books) -> None:
    books.trial_balance(account("2089", opening=-50_000, closing=-50_000))
    await books.held_back("inget eget utvecklingsarbete")

  async def test_releases_exactly_the_years_depreciation_of_a_marked_asset(self, books: Books) -> None:
    books.trial_balance(*DEPRECIATED, account("2089", opening=-240_000, closing=-240_000))
    books.register(asset(acquisition_cost=Decimal(300_000)), 240_000, 220_000)
    built = await books.proposed()
    moved = built["figures"]
    assert tuple(moved[key] for key in ("openingCarrying", "carryingAmount", "writtenOff", "toFund", "fromFund")) == (240_000, 220_000, 20_000, 0, 20_000)
    proposal = built["proposal"]
    assert (proposal["kind"], proposal["amount"], proposal["signedAmount"]) == ("fond_for_utvecklingsutgifter", 20_000, -20_000)
    assert booked(proposal["lines"]) == [("2089", 20_000, 0), ("2091", 0, 20_000)]
    assert built["warning"] is None

  async def test_moves_the_years_capitalisation_of_a_marked_asset_to_the_fund(self, books: Books) -> None:
    books.trial_balance(CAPITALISED)
    books.register(asset(acquisition_date="2026-03-01"), 0, 100_000)
    proposal = (await books.proposed())["proposal"]
    assert (proposal["amount"], proposal["signedAmount"]) == (100_000, 100_000)
    assert [line["account_number"] for line in proposal["lines"]] == ["2091", "2089"]

  async def test_keeps_a_fund_larger_than_the_own_development_and_says_so(self, books: Books) -> None:
    books.trial_balance(
      account("1010", opening=100_000, closing=100_000), account("1019", closing=-10_000), account("2089", opening=-150_000, closing=-150_000)
    )
    books.register(asset(), 100_000, 90_000)
    built = await books.proposed()
    # Only the year's 10 000 of depreciation comes back, not the 50 000 excess.
    assert built["proposal"]["signedAmount"] == -10_000
    assert re.search(r"50\s000 kr större", built["warning"])

  async def test_proposes_nothing_again_once_the_years_transfer_is_posted(self, books: Books) -> None:
    books.trial_balance(*DEPRECIATED, account("2089", opening=-240_000, closing=-220_000))
    books.register(asset(acquisition_cost=Decimal(300_000)), 240_000, 220_000)
    built = await books.proposed()
    assert (built["proposal"], built["warning"]) == (None, None)

  async def test_warns_instead_of_proposing_until_the_aktiveringsmodell_is_chosen(self, books: Books) -> None:
    await run(books.session, "UPDATE companies SET development_expenditure_model = NULL WHERE id = :c", c=books.company_id)
    books.trial_balance(CAPITALISED)
    books.register(asset(acquisition_date="2026-03-01"), 0, 100_000)
    await books.held_back("aktiveringsmodellen")

  async def test_waits_for_the_years_depreciation_of_the_own_development(self, books: Books) -> None:
    books.trial_balance(CAPITALISED)
    books.register(asset(acquisition_date="2026-03-01"), 0, 100_000)
    books.plant(development_fund, "propose_annual_postings", {"items": [{"asset": {"bas_asset_account": "1010"}, "existingJournalEntryId": None}]})
    await books.held_back("avskrivningar")

  async def test_a_fiscal_year_that_cannot_be_read_is_refused_and_a_missing_one_proposes_nothing(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    books.trial_balance(CAPITALISED)
    books.plant(development_fund, "resolve_accounting_framework", "k3")
    assert await build_development_fund_proposal(books.session, books.company_id, str(uuid4()), "aktiebolag") is None

    async def failing(session: AsyncSession, *_: Any) -> Any:
      async with session.begin_nested():
        await session.execute(text("SELECT no_such_column FROM fiscal_periods"))

    monkeypatch.setattr("api.closing.repository.fiscal_period_or_raise", failing)
    with pytest.raises(RuntimeError, match="^Kunde inte läsa räkenskapsåret: "):
      await books.build()

  async def test_reads_the_register_and_what_is_due_on_it(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    seed = await k3_company(session)
    await choose_model(session, seed.company_id, "capitalise")
    await insert_intangible(session, seed, "1010", True)
    await insert_intangible(session, seed, "1090", False)
    Planted(monkeypatch).plant(reports, "generate_trial_balance", {"rows": [CAPITALISED]})
    built = await build_development_fund_proposal(session, seed.company_id, str(seed.fiscal_period_id), "aktiebolag")
    assert built is not None
    assert (built["figures"]["capitalised"], built["figures"]["carryingAmount"]) == (100_000, 100_000)
    assert built["warning"].startswith("Bokför årets avskrivningar på utvecklingsutgifterna först")
