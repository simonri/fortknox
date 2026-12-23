"""Port of src/lib/core/bookkeeping/__tests__/opening-balance-split.test.ts (issue #3313: the year-end close splits next
year's IB per project).

buildOpeningBalanceLines is pure. fetchObjectClosingBalances and generateOpeningBalances read the registry and the
compute_object_closing_balances RPC and post through the engine; those are replaced where the TS mocked them (the
dimension registry read, the RPC, the trial balance, createJournalEntry), and the posted-IB re-read runs against the
database.
"""

import json
from typing import Any
from uuid import uuid4

import pytest
from api.bookkeeping import engine, year_end_service
from api.bookkeeping.opening_balance_split import build_opening_balance_lines, fetch_object_closing_balances
from api.bookkeeping.service import BookkeepingDatabaseError
from api.closing import service as closing
from api.dimensions import service as dimensions
from api.money import js_math_round
from api.reports import service as reports
from api.tests.bookkeeping.year_end_fakes import install_year_end_fakes
from api.tests.fixtures.pg import insert_posted_journal_entry, seed_company
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  install_year_end_fakes(monkeypatch)


def _r2(x: float) -> float:
  return js_math_round(x * 100) / 100


def net_by_bag(lines: list[dict[str, Any]]) -> dict[str, float]:
  # Number(x) of each amount: ledger's splitBalanceLines port answers Decimals, the TS numbers.
  out: dict[str, float] = {}
  for line in lines:
    bag = line.get("dimensions")
    key = line["account_number"] + (" " + json.dumps(bag, separators=(",", ":")) if bag is not None else "")
    out[key] = _r2(out.get(key, 0) + float(line["debit_amount"]) - float(line["credit_amount"]))
  return out


def net_by_account(lines: list[dict[str, Any]]) -> dict[str, float]:
  out: dict[str, float] = {}
  for line in lines:
    out[line["account_number"]] = _r2(out.get(line["account_number"], 0) + float(line["debit_amount"]) - float(line["credit_amount"]))
  return out


TB_ROWS = [
  {"account_number": "1470", "account_name": "Pågående arbeten", "account_class": 1, "closing_debit": 2100, "closing_credit": 0},
  {"account_number": "1510", "account_name": "Kundfordringar", "account_class": 1, "closing_debit": 500.004, "closing_credit": 0},
  {"account_number": "1930", "account_name": "Företagskonto", "account_class": 1, "closing_debit": 0.004, "closing_credit": 0},
  {"account_number": "2099", "account_name": "Årets resultat", "account_class": 2, "closing_debit": 0, "closing_credit": 2600},
  {"account_number": "3010", "account_name": "Försäljning", "account_class": 3, "closing_debit": 0, "closing_credit": 0},
]

ACCOUNTS = [
  {"account_number": r["account_number"], "account_name": r["account_name"], "net": r["closing_debit"] - r["closing_credit"]}
  for r in TB_ROWS
  if r["account_class"] <= 2
]


SPLIT = {"id": "6c1b0a52-0000-4000-8000-000000002027"}
FLAT = {"id": "6c1b0a52-0000-4000-8000-0000000f1a7e"}


def part(code: str, amount: float) -> dict[str, Any]:
  return {"dimensions": {"6": code}, "amount": amount}


class TestBuildOpeningBalanceLines:
  def test_keeps_every_account_total_exactly_as_the_one_line_per_account_ib_booked_it(self) -> None:
    lines = build_opening_balance_lines(ACCOUNTS, {"1470": [part("P1", 1300), part("P2", 500)], "1510": [part("P1", 700)]})
    assert net_by_account(lines) == {"1470": 2100, "1510": 500, "2099": -2600}
    assert net_by_bag(lines) == {
      '1470 {"6":"P1"}': 1300,
      '1470 {"6":"P2"}': 500,
      "1470": 300,
      '1510 {"6":"P1"}': 700,
      "1510": -200,
      "2099": -2600,
    }
    assert all(line["line_description"].startswith("Ingående balans: ") for line in lines)

  def test_is_the_per_account_ib_line_for_line_when_nothing_is_tagged(self) -> None:
    assert build_opening_balance_lines(ACCOUNTS, {}) == [
      {"account_number": "1470", "debit_amount": 2100, "credit_amount": 0, "line_description": "Ingående balans: Pågående arbeten"},
      {"account_number": "1510", "debit_amount": 500, "credit_amount": 0, "line_description": "Ingående balans: Kundfordringar"},
      {"account_number": "2099", "debit_amount": 0, "credit_amount": 2600, "line_description": "Ingående balans: Årets resultat"},
    ]

  def test_carries_offsetting_projects_on_an_account_whose_total_is_zero(self) -> None:
    lines = build_opening_balance_lines(
      [{"account_number": "1930", "account_name": "Företagskonto", "net": 0.004}], {"1930": [part("P1", 40), part("P2", -40)]}
    )
    assert net_by_bag(lines) == {'1930 {"6":"P1"}': 40, '1930 {"6":"P2"}': -40}
    assert net_by_account(lines) == {"1930": 0}


VAT_ACCOUNTS = [
  {"account_number": "1510", "account_name": "Kundfordringar", "net": 2500},
  {"account_number": "2611", "account_name": "Utgående moms 25 %", "net": -300},
  {"account_number": "2650", "account_name": "Redovisningskonto för moms", "net": -200},
  {"account_number": "2099", "account_name": "Årets resultat", "net": -2000},
]
VAT_OBJECTS = {"1510": [part("P1", 1250), part("P2", 1250)], "2611": [part("P1", -250), part("P2", -250)]}


class TestVatAccountsAreNeverSplit:
  def test_books_a_26xx_account_with_project_balances_as_one_untagged_ib_line(self) -> None:
    lines = build_opening_balance_lines(VAT_ACCOUNTS, VAT_OBJECTS)
    assert [l for l in lines if l["account_number"] == "2611"] == [
      {"account_number": "2611", "debit_amount": 0, "credit_amount": 300, "line_description": "Ingående balans: Utgående moms 25 %"}
    ]
    assert all("dimensions" not in l for l in lines if l["account_number"].startswith("26"))

  def test_keeps_the_per_project_lines_on_1510(self) -> None:
    lines = build_opening_balance_lines(VAT_ACCOUNTS, VAT_OBJECTS)
    assert net_by_bag([l for l in lines if l["account_number"] == "1510"]) == {'1510 {"6":"P1"}': 1250, '1510 {"6":"P2"}': 1250}

  def test_keeps_every_account_total_and_the_entry_balanced(self) -> None:
    lines = build_opening_balance_lines(VAT_ACCOUNTS, VAT_OBJECTS)
    assert net_by_account(lines) == {"1510": 2500, "2611": -300, "2650": -200, "2099": -2000}
    debit = _r2(sum(l["debit_amount"] for l in lines))
    credit = _r2(sum(l["credit_amount"] for l in lines))
    assert debit == credit
    assert debit > 0

  def test_books_nothing_for_26xx_project_balances_on_an_account_the_rows_lack(self) -> None:
    lines = build_opening_balance_lines(
      [{"account_number": "1930", "account_name": "Företagskonto", "net": 100}, {"account_number": "2081", "account_name": "Aktiekapital", "net": -100}],
      {"2641": [part("P1", 80), part("P2", -80)]},
    )
    assert not any(l["account_number"] == "2641" for l in lines)
    assert net_by_account(lines) == {"1930": 100, "2081": -100}


def registry(monkeypatch: pytest.MonkeyPatch, dims: set[str] | Exception) -> None:
  async def fake(*args: Any) -> set[str]:
    if isinstance(dims, Exception):
      raise dims
    return dims

  monkeypatch.setattr(dimensions, "fetch_accumulating_dimensions", fake)


def rpc(monkeypatch: pytest.MonkeyPatch, rows: list[Any] | Exception) -> list[tuple[Any, ...]]:
  calls: list[tuple[Any, ...]] = []

  async def fake(*args: Any) -> list[Any]:
    calls.append(args)
    if isinstance(rows, Exception):
      raise rows
    return rows

  monkeypatch.setattr(closing, "compute_object_closing_balances", fake)
  return calls


@pytest.mark.asyncio
class TestFetchObjectClosingBalances:
  async def test_asks_for_the_registrys_accumulating_dimensions_and_groups_the_rows_per_account(self, monkeypatch: pytest.MonkeyPatch) -> None:
    registry(monkeypatch, {"6"})
    calls = rpc(
      monkeypatch,
      [
        {"account_number": "1470", "dimensions": {"6": "P1"}, "net": "1300.00"},
        {"account_number": "1470", "dimensions": {"6": "P2"}, "net": 500},
        {"account_number": "1510", "dimensions": {"6": "P1"}, "net": 0},
      ],
    )
    result = await fetch_object_closing_balances(None, "co-1", "fp-2026")  # type: ignore[arg-type]
    assert calls == [(None, "co-1", "fp-2026", ["6"])]
    assert result == {"1470": [part("P1", 1300), part("P2", 500)]}

  async def test_leaves_malformed_legacy_bags_out_of_the_split(self, monkeypatch: pytest.MonkeyPatch) -> None:
    registry(monkeypatch, {"6"})
    rpc(
      monkeypatch,
      [
        {"account_number": "1470", "dimensions": {"6": 42}, "net": 100},
        {"account_number": "1470", "dimensions": {"6": "x" * 41}, "net": 100},
        {"account_number": "1470", "dimensions": {"6": 'P"1'}, "net": 100},
        {"account_number": "1470", "dimensions": {"06": "P1"}, "net": 100},
        {"account_number": "1470", "dimensions": ["P1"], "net": 100},
        {"account_number": "1470", "dimensions": {"6": "P2"}, "net": 200},
      ],
    )
    assert await fetch_object_closing_balances(None, "co-1", "fp") == {"1470": [part("P2", 200)]}  # type: ignore[arg-type]

  async def test_does_not_call_the_rpc_when_no_dimension_accumulates(self, monkeypatch: pytest.MonkeyPatch) -> None:
    registry(monkeypatch, set())
    calls = rpc(monkeypatch, [])
    assert await fetch_object_closing_balances(None, "co-1", "fp") == {}  # type: ignore[arg-type]
    assert calls == []

  async def test_throws_on_a_registry_or_rpc_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
    registry(monkeypatch, RuntimeError("Failed to read the dimension registry: down"))
    with pytest.raises(RuntimeError, match="registry"):
      await fetch_object_closing_balances(None, "co-1", "fp")  # type: ignore[arg-type]
    registry(monkeypatch, {"6"})
    rpc(monkeypatch, RuntimeError("timeout"))
    with pytest.raises(RuntimeError, match="compute_object_closing_balances failed: timeout"):
      await fetch_object_closing_balances(None, "co-1", "fp")  # type: ignore[arg-type]


class Posts:
  def __init__(self, outcomes: list[Any]) -> None:
    self.outcomes = outcomes
    self.calls: list[tuple[dict[str, Any], dict[str, Any]]] = []

  async def __call__(self, session: Any, company_id: Any, user_id: Any, input_: dict[str, Any], *args: Any) -> Any:
    self.calls.append((input_, args[2] if len(args) > 2 else {}))
    outcome = self.outcomes.pop(0) if self.outcomes else {"id": str(uuid4())}
    if isinstance(outcome, Exception):
      raise outcome
    return outcome


@pytest.mark.asyncio
class TestGenerateOpeningBalances:
  @pytest.fixture(autouse=True)
  def _tb(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def tb(*args: Any, **kwargs: Any) -> dict[str, Any]:
      return {"rows": TB_ROWS, "totalDebit": 0, "totalCredit": 0, "isBalanced": True}

    monkeypatch.setattr(reports, "generate_trial_balance", tb)
    self.next_id = str(uuid4())

    async def next_period(*args: Any) -> dict[str, Any]:
      return {"id": self.next_id, "name": "2027", "period_start": "2027-01-01", "period_end": "2027-12-31"}

    monkeypatch.setattr(year_end_service, "fetch_period", next_period)

  def posts(self, monkeypatch: pytest.MonkeyPatch, *outcomes: Any) -> Posts:
    fake = Posts(list(outcomes))
    monkeypatch.setattr(engine, "create_journal_entry", fake)
    return fake

  async def generate(self, session: AsyncSession) -> Any:
    return await year_end_service.generate_opening_balances(session, uuid4(), uuid4(), str(uuid4()), self.next_id)

  async def test_books_the_split_ib_with_the_replayed_bags(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    registry(monkeypatch, {"6"})
    rpc(monkeypatch, [{"account_number": "1470", "dimensions": {"6": "P-ARKIV"}, "net": 1300}])
    posts = self.posts(monkeypatch, SPLIT)
    assert await self.generate(session) == SPLIT
    input_, kwargs = posts.calls[0]
    assert (input_["fiscal_period_id"], input_["entry_date"], input_["source_type"]) == (self.next_id, "2027-01-01", "opening_balance")
    assert net_by_bag(input_["lines"]) == {'1470 {"6":"P-ARKIV"}': 1300, "1470": 800, "1510": 500, "2099": -2600}
    assert kwargs == {"replayDimensions": True}

  async def test_falls_back_to_one_line_per_account_when_the_split_cannot_be_computed(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    registry(monkeypatch, {"6"})
    rpc(monkeypatch, RuntimeError("statement timeout"))
    posts = self.posts(monkeypatch)
    await self.generate(session)
    input_, _ = posts.calls[0]
    assert all("dimensions" not in l for l in input_["lines"])
    assert net_by_bag(input_["lines"]) == {"1470": 2100, "1510": 500, "2099": -2600}

  async def test_books_the_ib_per_account_when_the_database_refuses_the_split_post(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    registry(monkeypatch, {"6"})
    rpc(monkeypatch, [{"account_number": "1470", "dimensions": {"6": "P1"}, "net": 1300}])
    posts = self.posts(monkeypatch, BookkeepingDatabaseError("create_entry_lines", 'violates check constraint "jel_dimensions_well_formed"', "23514"), FLAT)
    assert await self.generate(session) == FLAT
    assert len(posts.calls) == 2
    retry_input, retry_kwargs = posts.calls[1]
    assert net_by_bag(retry_input["lines"]) == {"1470": 2100, "1510": 500, "2099": -2600}
    assert retry_kwargs == {}

  async def test_does_not_retry_a_failure_that_may_have_posted_or_an_ib_without_a_split(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    registry(monkeypatch, {"6"})
    rpc(monkeypatch, [{"account_number": "1470", "dimensions": {"6": "P1"}, "net": 1300}])
    posts = self.posts(monkeypatch, RuntimeError("handler failed after commit"))
    with pytest.raises(RuntimeError, match="after commit"):
      await self.generate(session)
    assert len(posts.calls) == 1

    registry(monkeypatch, set())
    posts = self.posts(monkeypatch, BookkeepingDatabaseError("commit_entry", "period locked"))
    with pytest.raises(BookkeepingDatabaseError, match="period locked"):
      await self.generate(session)
    assert len(posts.calls) == 1

  @pytest.fixture
  def split(self, monkeypatch: pytest.MonkeyPatch) -> None:
    registry(monkeypatch, {"6"})
    rpc(monkeypatch, [{"account_number": "1470", "dimensions": {"6": "P1"}, "net": 1300}])

  async def test_does_not_retry_a_commit_error_without_a_postgres_code(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, split: None) -> None:
    posts = self.posts(monkeypatch, BookkeepingDatabaseError("commit_entry", "TypeError: fetch failed", ""))
    with pytest.raises(BookkeepingDatabaseError, match="fetch failed"):
      await self.generate(session)
    assert len(posts.calls) == 1

  async def test_retries_a_commit_the_database_rejected_once_a_read_confirms_no_ib_is_posted(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, split: None
  ) -> None:
    posts = self.posts(monkeypatch, BookkeepingDatabaseError("commit_entry", "trigger refused the line", "P0001"), FLAT)
    assert await self.generate(session) == FLAT
    assert len(posts.calls) == 2

  async def test_does_not_retry_when_the_next_period_already_holds_a_posted_ib(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, split: None
  ) -> None:
    s = await seed_company(session)
    self.next_id = str(s.fiscal_period_id)
    await insert_posted_journal_entry(session, s, voucher_number=1, source_type="opening_balance")

    async def none_before(*_: Any) -> None:
      """The one-IB-per-year read before the post found none, as the TS mocks it: this one was posted meanwhile."""

    monkeypatch.setattr(year_end_service, "assert_no_opening_balance", none_before)
    posts = self.posts(monkeypatch, BookkeepingDatabaseError("commit_entry", "trigger refused the line", "P0001"))
    with pytest.raises(BookkeepingDatabaseError, match="trigger refused"):
      await year_end_service.generate_opening_balances(session, s.company_id, s.user_id, str(uuid4()), self.next_id)
    assert len(posts.calls) == 1

  async def test_does_not_retry_when_the_posted_ib_read_fails(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, split: None) -> None:
    async def read_fails(*args: Any) -> None:
      return None  # _all's answer to a refused read

    monkeypatch.setattr(year_end_service, "_all", read_fails)
    posts = self.posts(monkeypatch, BookkeepingDatabaseError("create_entry_lines", 'violates check constraint "jel_dimensions_well_formed"', "23514"))
    with pytest.raises(BookkeepingDatabaseError, match="jel_dimensions_well_formed"):
      await self.generate(session)
    assert len(posts.calls) == 1

  async def test_treats_an_ib_whose_only_project_balances_are_on_26xx_as_unsplit(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    registry(monkeypatch, {"6"})
    rpc(monkeypatch, [{"account_number": "2611", "dimensions": {"6": "P1"}, "net": -250}])
    posts = self.posts(monkeypatch, BookkeepingDatabaseError("commit_entry", "period locked", "P0001"))
    with pytest.raises(BookkeepingDatabaseError, match="period locked"):
      await self.generate(session)
    assert len(posts.calls) == 1
    assert all("dimensions" not in l for l in posts.calls[0][0]["lines"])
