"""Port of src/lib/import/opening-balance/__tests__/split-per-project.test.ts ("Dela upp IB per projekt", issue #3313).

The plan is pure. The doors run on real books, where the TS mocked the tables: 2025 closed with 1300 on P1 and 500 on P2
in 1470, and 2026 opened with one untagged line (1470 2100). Only what the engine refuses for reasons of timing is
stood in for."""

from collections.abc import Sequence
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import service as bookkeeping
from api.bookkeeping.journal_rpc import RpcError
from api.sie.opening_balance.split_per_project import (
  MAX_NEW_LINES_PER_RATTELSE,
  CurrentIbLine,
  SplitAccountPlan,
  plan_opening_balance_split,
  plan_rattelse_calls,
)
from api.sie.service import preview_opening_balance_split, split_opening_balances_per_project
from api.tests.fixtures.pg import Line, Seeded, insert_fiscal_period, insert_posted_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def _line(account: str, amount: float, bag: dict[str, str] | None = None, *, currency: str = "SEK") -> CurrentIbLine:
  signed = Decimal(str(amount))
  return {
    "id": str(uuid4()),
    "account_number": account,
    "debit_amount": max(signed, Decimal(0)),
    "credit_amount": max(-signed, Decimal(0)),
    "line_description": f"IB {account}",
    "dimensions": bag or {},
    "currency": currency,
  }


def _projects(**amounts: float) -> list[dict[str, Any]]:
  return [{"dimensions": {"6": code}, "amount": amount} for code, amount in amounts.items()]


def _plan(lines: Sequence[CurrentIbLine], objects: dict[str, list[dict[str, Any]]], **options: Any) -> list[SplitAccountPlan]:
  return plan_opening_balance_split(current_lines=lines, object_balances=objects, **options)


def _nets(lines: Sequence[Any]) -> dict[str, Decimal]:
  """The net per project; '' is the untagged remainder."""
  out: dict[str, Decimal] = {}
  for line in lines:
    key = line["dimensions"].get("6", str(line["dimensions"] or ""))
    out[key] = out.get(key, Decimal(0)) + line["amount"]
  return out


def _sum(lines: Sequence[Any]) -> Decimal:
  return sum((line["amount"] for line in lines), Decimal(0))


def _skip(plan: SplitAccountPlan) -> tuple[str, str | None]:
  return plan["status"], plan["skip_reason"]


class TestPlan:
  def test_one_line_per_project_and_the_remainder_keep_the_total(self) -> None:
    lines = [_line("1470", 2100), _line("2081", -2100)]
    [plan] = _plan(lines, {"1470": _projects(P1=1300, P2=500)}, account_names={"1470": "Pågående arbeten"})
    # 2081 had no project balance: not even listed.
    assert (plan["account_number"], plan["status"], plan["total"]) == ("1470", "change", 2100)
    assert _nets(plan["proposed_lines"]) == {"P1": 1300, "P2": 500, "": 300}
    first = plan["proposed_lines"][0]
    assert (first["debit_amount"], first["credit_amount"], first["line_description"]) == (1300, 0, "Ingående balans: Pågående arbeten")

  def test_a_negative_remainder_when_the_projects_exceed_the_ib(self) -> None:
    [plan] = _plan([_line("1470", 1000)], {"1470": _projects(P1=1300, P2=500)})
    assert _nets(plan["proposed_lines"]) == {"P1": 1300, "P2": 500, "": -800}
    [remainder] = [line for line in plan["proposed_lines"] if not line["dimensions"]]
    assert (remainder["debit_amount"], remainder["credit_amount"], remainder["amount"]) == (0, 800, -800)

  def test_offsetting_projects_on_an_account_whose_ib_is_zero(self) -> None:
    [plan] = _plan([], {"1510": _projects(P1=400, P2=-400)})
    assert plan["total"] == 0
    assert _nets(plan["proposed_lines"]) == {"P1": 400, "P2": -400}
    assert (plan["proposed_lines"][1]["debit_amount"], plan["proposed_lines"][1]["credit_amount"]) == (0, 400)

  def test_rounds_to_the_ore_without_moving_the_total(self) -> None:
    [plan] = _plan([_line("1470", 0.3)], {"1470": _projects(P1=0.1 + 0.2 - 0.2, P2=0.10000000000000003, P3=1 / 3)})
    assert _nets(plan["proposed_lines"]) == {"P1": Decimal("0.1"), "P2": Decimal("0.1"), "P3": Decimal("0.33"), "": Decimal("-0.23")}
    assert _sum(plan["proposed_lines"]) == Decimal("0.3")

  def test_an_ib_already_split_is_unchanged_and_one_split_otherwise_is_left_alone(self) -> None:
    objects = {"1470": _projects(P1=1300, P2=500)}
    p1, p2 = {"6": "P1"}, {"6": "P2"}
    already = [_line("1470", 1000, p1), _line("1470", 300, p1), _line("1470", 500, p2), _line("1470", 100), _line("1470", 200)]
    assert _skip(_plan(already, objects)[0]) == ("unchanged", None)
    assert _skip(_plan([_line("1470", 1800, p1), _line("1470", 300)], objects)[0]) == ("skipped", "existing_split")

  def test_leaves_accounts_without_a_tagged_balance_and_the_vat_accounts(self) -> None:
    objects = {"1470": _projects(P1=0, P2=0.001), "2611": _projects(P1=-250), "1510": _projects(P1=800)}
    plans = _plan([_line("1470", 500), _line("2611", -250), _line("1510", 800)], objects)
    assert [plan["account_number"] for plan in plans] == ["1510"]

  def test_drops_the_tag_of_a_resetting_dimension(self) -> None:
    [plan] = _plan([_line("1470", 1000, {"1": "K1"})], {"1470": _projects(P1=1000)})
    assert plan["status"] == "change"
    assert [line["dimensions"] for line in plan["proposed_lines"]] == [{"6": "P1"}]

  def test_never_overwrites_a_split_from_another_source(self) -> None:
    # Imported with #OIB: P1 carries the old system's 5000, where last year here only holds 300.
    objects = {"1470": _projects(P1=300)}
    [plan] = _plan([_line("1470", 5000, {"6": "P1"}), _line("1470", 1000)], objects, accumulating_dimensions={"6"})
    assert (*_skip(plan), plan["total"]) == ("skipped", "existing_split", 6000)
    [other] = _plan([_line("1470", 700, {"6": "P9"}), _line("1470", 300)], objects)
    assert _skip(other) == ("skipped", "existing_split")

  def test_splits_on_from_project_lines_it_agrees_with(self) -> None:
    lines = [_line("1470", 1300, {"6": "P1"}), _line("1470", 800)]
    [partial] = _plan(lines, {"1470": _projects(P1=1300, P2=500)}, accumulating_dimensions={"6"})
    assert partial["status"] == "change"
    assert _nets(partial["proposed_lines"]) == {"P1": 1300, "P2": 500, "": 300}
    [resetting] = _plan([_line("1470", 1000, {"1": "K1"})], {"1470": _projects(P1=1000)}, accumulating_dimensions={"6"})
    assert resetting["status"] == "change"

  def test_skips_what_the_inline_rattelse_cannot_strike(self) -> None:
    documented = _line("1510", 500)
    objects = {"1930": _projects(P1=1000), "1510": _projects(P1=500)}
    plans = _plan([_line("1930", 1000, currency="EUR"), documented], objects, line_ids_with_documents={documented["id"]})
    assert [(plan["account_number"], plan["skip_reason"]) for plan in plans] == [("1510", "line_document"), ("1930", "foreign_currency")]


class TestRattelseCalls:
  def _account(self, number: str, parts: int, total: int, lines: Sequence[CurrentIbLine] | None = None) -> SplitAccountPlan:
    projects = _projects(**{f"P{i + 1}": 10 for i in range(parts)})
    [plan] = _plan([_line(number, total)] if lines is None else lines, {number: projects})
    return plan

  def test_packs_accounts_into_calls_of_at_most_100_lines(self) -> None:
    calls = plan_rattelse_calls([self._account(number, 40, 1000) for number in ("1470", "1510", "1610")])
    assert [[step.account_number for step in call] for call in calls] == [["1470", "1510"], ["1610"]]
    assert all(sum(len(step.add) for step in call) <= MAX_NEW_LINES_PER_RATTELSE for call in calls)

  def test_a_large_account_takes_several_calls_and_an_interrupted_one_resumes(self) -> None:
    plan = self._account("1510", 250, 3000)
    calls = plan_rattelse_calls([plan])
    assert [step.kind for [step] in calls] == ["initial", "continue", "continue"]

    # Applied as the engine does, every call keeps the account at its total.
    state: list[Any] = []
    for [step] in calls:
      assert len(step.add) <= MAX_NEW_LINES_PER_RATTELSE
      state = [line for line in state if line["dimensions"]] + step.add
      assert _sum(state) == 3000
    assert _nets(state) == _nets(plan["proposed_lines"])

  def test_resumes_an_account_an_interrupted_run_left_half_split(self) -> None:
    plan = self._account("1510", 250, 3000)
    [first] = plan_rattelse_calls([plan])[0]
    booked = [_line("1510", float(line["amount"]), line["dimensions"]) for line in first.add]
    replanned = self._account("1510", 250, 3000, booked)
    assert replanned["status"] == "change"
    resumed = plan_rattelse_calls([replanned])
    assert [step.kind for [step] in resumed] == ["continue", "continue"]
    # The engine refuses to strike and re-add the lines in place.
    in_place = {line["dimensions"].get("6") for line in first.add} - {None}
    assert not any(line["dimensions"].get("6") in in_place for [step] in resumed for line in step.add)

    state: list[Any] = list(first.add)
    for [step] in resumed:
      state = [line for line in state if line["dimensions"]] + step.add
      assert _sum(state) == 3000
    assert _nets(state) == _nets(plan["proposed_lines"])

  def test_plans_nothing_for_unchanged_or_skipped_accounts(self) -> None:
    unchanged: SplitAccountPlan = {**self._account("1470", 2, 20), "status": "unchanged"}
    skipped: SplitAccountPlan = {**self._account("1510", 2, 20), "status": "skipped"}
    assert plan_rattelse_calls([unchanged, skipped]) == []


IB = (Line("1470", debit_amount=2100, line_description="IB 1470"), Line("2081", credit_amount=2100, line_description="IB 2081"))
SPLIT_IB = (
  Line("1470", debit_amount=1300, dimensions={"6": "P1"}),
  Line("1470", debit_amount=500, dimensions={"6": "P2"}),
  Line("1470", debit_amount=300),
  Line("2081", credit_amount=2100),
)
YEAR_BEFORE = (
  Line("1470", debit_amount=1300, dimensions={"1": "K1", "6": "P1"}),
  Line("1470", debit_amount=500, dimensions={"6": "P2"}),
  Line("1930", credit_amount=1800),
)


class Books:
  """A company whose 2026 is up for the split. `seeded` names 2026."""

  def __init__(self, session: AsyncSession, seeded: Seeded, previous: UUID, ib: UUID) -> None:
    self.session, self.seeded, self.previous, self.ib = session, seeded, previous, ib

  async def run(self, statement: str, **params: Any) -> Any:
    return await self.session.execute(text(statement), {"c": self.seeded.company_id, "p": self.seeded.fiscal_period_id, **params})

  async def set_year(self, assignment: str) -> None:
    await self.run(f"UPDATE fiscal_periods SET {assignment} WHERE id = :p AND company_id = :c")

  async def lock_through(self, day: str) -> None:
    await self.run(
      "INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through) VALUES (:c, :u, :day) "
      + "ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = excluded.bookkeeping_locked_through",
      u=self.seeded.user_id,
      day=date.fromisoformat(day),
    )

  async def preview(self) -> dict[str, Any]:
    outcome = await preview_opening_balance_split(self.session, self.seeded.company_id, self.seeded.user_id, fiscal_period_id=self.seeded.fiscal_period_id)
    assert outcome["ok"], outcome
    return outcome["data"]

  async def split(self, **options: Any) -> dict[str, Any]:
    return await split_opening_balances_per_project(
      self.session, self.seeded.company_id, self.seeded.user_id, fiscal_period_id=self.seeded.fiscal_period_id, **options
    )

  async def lines(self) -> list[dict[str, Any]]:
    found = await self.run(
      "SELECT id, account_number, debit_amount, credit_amount, debit_amount - credit_amount AS amount, line_description, dimensions "
      + "FROM journal_entry_lines WHERE journal_entry_id = :ib AND account_number = '1470'",
      ib=self.ib,
    )
    return [dict(row) for row in found.mappings()]


async def _books(
  session: AsyncSession,
  *,
  ib: Sequence[Line] = IB,
  before: Sequence[Line] = YEAR_BEFORE,
  previous_year: int = 2025,
  unregistered: str | None = None,
  linked: bool = True,
) -> Books:
  seeded = await seed_company(session)
  company, user = seeded.company_id, seeded.user_id
  await session.execute(
    text("""
      INSERT INTO dimensions (company_id, sie_dim_no, name, resets_annually, is_system, sort_order)
      VALUES (:c, 1, 'Kostnadsställe', true, true, 10), (:c, 6, 'Projekt', false, true, 20)
      ON CONFLICT (company_id, sie_dim_no) DO NOTHING
    """),
    {"c": company},
  )
  tags = {tag for line in before for tag in line.dimensions.items() if tag[1] != unregistered}
  for dimension, code in sorted(tags):
    await session.execute(
      text("""
        INSERT INTO dimension_values (company_id, dimension_id, code, name)
        SELECT :c, id, :code, 'Kv. ' || :code FROM dimensions WHERE company_id = :c AND sie_dim_no = :dimension
      """),
      {"c": company, "code": code, "dimension": int(dimension)},
    )
  for account, name in {"1470": "Pågående arbeten", **{line.account_number: "Konto" for line in (*ib, *before) if line.account_number != "1470"}}.items():
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
        VALUES (:u, :c, :n, :name, CAST(left(:n, 1) AS int), 'asset', 'debit') ON CONFLICT DO NOTHING
      """),
      {"u": user, "c": company, "n": account, "name": name},
    )
  start, end = date(previous_year, 1, 1), date(previous_year, 12, 31)
  previous = await insert_fiscal_period(session, user, company, period_start=start, period_end=end, name=str(previous_year))
  await insert_posted_journal_entry(session, replace(seeded, fiscal_period_id=previous), voucher_number=1, lines=before, entry_date=end)
  # A finished project, archived during the year: still carried.
  await session.execute(text("UPDATE dimension_values SET is_active = false WHERE company_id = :c AND code = 'P2'"), {"c": company})
  await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :p"), {"p": previous})
  entry = await insert_posted_journal_entry(session, seeded, voucher_number=1, lines=ib, entry_date=date(2026, 1, 1), source_type="opening_balance")
  books = Books(session, seeded, previous, entry)
  if linked:
    await books.set_year(f"opening_balance_entry_id = '{entry}', opening_balances_set = true")
  return books


@pytest.fixture
def rattelser(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
  """The inline rättelser handed to the engine, which books them."""
  calls: list[tuple[Any, ...]] = []
  book = bookkeeping.correct_entry_lines_inline

  async def recorded(session: AsyncSession, *args: Any) -> dict[str, Any]:
    calls.append(args)
    return await book(session, *args)

  monkeypatch.setattr(bookkeeping, "correct_entry_lines_inline", recorded)
  return calls


def _refuse(monkeypatch: pytest.MonkeyPatch, message: str, code: str = "P0001", *, call: int = 1) -> None:
  """The engine refuses the rättelse numbered `call`, counted from here."""
  book = bookkeeping.correct_entry_lines_inline
  made = 0

  async def refusing(*args: Any) -> dict[str, Any]:
    nonlocal made
    made += 1
    if made == call:
      raise RpcError(message, code)
    return await book(*args)

  monkeypatch.setattr(bookkeeping, "correct_entry_lines_inline", refusing)


@pytest.mark.asyncio
class TestPreview:
  async def test_carries_only_accumulating_dimensions(self, session: AsyncSession) -> None:
    books = await _books(session)
    preview = await books.preview()
    [account] = preview["accounts"]
    assert {key: preview[key] for key in ("journal_entry_id", "voucher", "source_fiscal_period_id", "source_fiscal_period_name", "source_period_closed")} == {
      "journal_entry_id": str(books.ib),
      "voucher": "A1",
      "source_fiscal_period_id": str(books.previous),
      "source_fiscal_period_name": "2025",
      "source_period_closed": True,
    }
    assert (preview["accumulating_dimensions"], preview["method"], preview["unresolved_dimensions"]) == (["6"], "inline_rattelse", [])
    assert (preview["accounts_to_change"], preview["can_apply"], preview["blocked"]) == (1, True, None)
    assert [line["journal_entry_line_id"] for line in account["current_lines"]] == [str(line["id"]) for line in await books.lines()]
    assert _nets(account["proposed_lines"]) == {"P1": 1300, "P2": 500, "": 300}
    assert preview["dimension_values"] == [
      {"sie_dim_no": "6", "code": "P1", "name": "Kv. P1", "is_active": True},
      {"sie_dim_no": "6", "code": "P2", "name": "Kv. P2", "is_active": False},
    ]
    assert len(preview["fingerprint"]) == 32

  async def test_shows_the_plan_for_a_locked_year_and_what_to_open(self, session: AsyncSession) -> None:
    books = await _books(session)
    await books.set_year("locked_at = now()")
    preview = await books.preview()
    assert (preview["accounts_to_change"], preview["can_apply"], preview["blocked"]["code"]) == (1, False, "OB_SPLIT_PERIOD_LOCKED")
    assert "Lås upp året först" in preview["blocked"]["message_sv"]

  async def test_fails_when_the_lock_date_cannot_be_read(self, session: AsyncSession) -> None:
    books = await _books(session)
    await books.run("ALTER TABLE company_settings RENAME COLUMN bookkeeping_locked_through TO locked_through")
    outcome = await preview_opening_balance_split(session, books.seeded.company_id, books.seeded.user_id, fiscal_period_id=books.seeded.fiscal_period_id)
    assert (outcome["ok"], outcome["code"]) == (False, "OB_SPLIT_FAILED")

  async def test_answers_not_found_for_another_companys_year(self, session: AsyncSession) -> None:
    theirs, own = await seed_company(session), await seed_company(session)
    not_found = {"ok": False, "code": "OB_PERIOD_NOT_FOUND"}
    assert await preview_opening_balance_split(session, own.company_id, own.user_id, fiscal_period_id=theirs.fiscal_period_id) == not_found
    assert await split_opening_balances_per_project(session, own.company_id, own.user_id, fiscal_period_id=theirs.fiscal_period_id) == not_found

  async def test_prices_the_split_at_its_largest_side(self, session: AsyncSession) -> None:
    assert (await (await _books(session)).preview())["changed_amount_sek"] == 2100
    # A credit account is priced on its credit side, never at zero.
    ib = (Line("1930", debit_amount=4000), Line("2440", credit_amount=4000))
    before = (Line("1930", debit_amount=2500), Line("2440", credit_amount=2500, dimensions={"6": "P1"}))
    assert (await (await _books(session, ib=ib, before=before)).preview())["changed_amount_sek"] == 4000


@pytest.mark.asyncio
class TestSplit:
  async def test_books_one_rattelse_of_the_same_verifikat(self, session: AsyncSession, rattelser: list[Any]) -> None:
    books = await _books(session)
    [untagged] = await books.lines()
    outcome = await books.split()
    assert outcome["ok"], outcome
    data = outcome["data"]
    assert (data["journal_entry_id"], data["applied"], data["accounts_changed"]) == (str(books.ib), True, ["1470"])
    assert (data["lines_struck"], data["lines_added"], len(data["rattelse_log_ids"])) == (1, 3, 1)
    [(company, entry, strike, new_lines, actor)] = rattelser
    assert (company, entry, strike, actor) == (books.seeded.company_id, books.ib, [untagged["id"]], books.seeded.user_id)
    text_ = "Ingående balans: Pågående arbeten"
    assert new_lines == [
      {"account_number": "1470", "debit_amount": amount, "credit_amount": 0, "line_description": text_, "dimensions": bag}
      for amount, bag in ((1300, {"6": "P1"}), (500, {"6": "P2"}), (300, {}))
    ]
    assert _nets(await books.lines()) == {"P1": 1300, "P2": 500, "": 300}

  async def test_a_split_already_in_place_writes_nothing_even_in_a_locked_year(self, session: AsyncSession, rattelser: list[Any]) -> None:
    books = await _books(session, ib=SPLIT_IB)
    await books.set_year("locked_at = now()")
    data = (await books.split())["data"]
    assert (data["applied"], data["accounts_changed"], data["lines_added"], rattelser) == (False, [], 0, [])

  @pytest.mark.parametrize(
    ("year", "code"), [("locked_at = now()", "OB_SPLIT_PERIOD_LOCKED"), ("is_closed = true, closed_at = now()", "OB_SPLIT_PERIOD_CLOSED")]
  )
  async def test_refuses_a_locked_or_closed_year(self, session: AsyncSession, rattelser: list[Any], year: str, code: str) -> None:
    books = await _books(session)
    await books.set_year(year)
    assert await books.split() == {"ok": False, "code": code}
    assert rattelser == []

  async def test_refuses_behind_the_lock_date_and_under_a_bokslut(self, session: AsyncSession) -> None:
    locked = await _books(session)
    await locked.lock_through("2026-03-31")
    details = {"lockDate": "2026-03-31", "entryDate": "2026-01-01"}
    assert await locked.split() == {"ok": False, "code": "OB_COMPANY_LOCK_DATE", "details": details}
    assert "låst t.o.m. 2026-03-31" in (await locked.preview())["blocked"]["message_sv"]

    closed = await _books(session)
    await insert_posted_journal_entry(session, closed.seeded, voucher_number=2, entry_date=date(2026, 12, 31), source_type="year_end")
    # Before the engine, which refuses it too.
    assert (await closed.preview())["blocked"]["code"] == "OB_CORRECT_YEAR_END_EXISTS"
    assert await closed.split() == {"ok": False, "code": "OB_CORRECT_YEAR_END_EXISTS"}

  async def test_refuses_a_project_the_registry_does_not_hold(self, session: AsyncSession, rattelser: list[Any]) -> None:
    books = await _books(session, unregistered="P2")
    outcome = await books.split()
    missing = {"sie_dim_no": "6", "code": "P2", "reason": "unknown_value", "accounts": ["1470"]}
    assert (outcome["code"], outcome["details"]) == ("OB_SPLIT_DIMENSION_UNRESOLVED", {"unresolved": [missing]})
    assert "P2 (dimension 6)." in outcome["messageSv"]
    assert rattelser == []

  async def test_refuses_when_the_split_is_no_longer_the_one_previewed(self, session: AsyncSession, rattelser: list[Any]) -> None:
    books = await _books(session)
    reviewed = (await books.preview())["fingerprint"]
    stale = await books.split(expected_fingerprint="stale")
    assert (stale["ok"], stale["code"], stale["details"]) == (False, "OB_SPLIT_PROPOSAL_CHANGED", {"fingerprint": reviewed})
    assert rattelser == []
    applied = await books.split(expected_fingerprint=reviewed)
    assert (applied["data"]["applied"], applied["data"]["fingerprint"]) == (True, reviewed)

  async def test_a_dry_run_answers_the_preview(self, session: AsyncSession, rattelser: list[Any]) -> None:
    outcome = await (await _books(session)).split(dry_run=True)
    assert (outcome["ok"], outcome["dryRun"], outcome["preview"]["accounts_to_change"], outcome["preview"]["can_apply"]) == (True, True, 1, True)
    assert rattelser == []

  async def test_a_dry_run_refuses_a_no_op(self, session: AsyncSession, rattelser: list[Any]) -> None:
    outcome = await (await _books(session, ib=SPLIT_IB)).split(dry_run=True)
    assert outcome == {"ok": False, "code": "OB_SPLIT_NOTHING_TO_DO", "details": {"accounts_unchanged": 1, "accounts_skipped": []}}
    assert rattelser == []

  async def test_refuses_without_the_year_before_or_an_ib(self, session: AsyncSession) -> None:
    # Never an earlier year across a gap.
    gap = await _books(session, previous_year=2024)
    assert await gap.split() == {"ok": False, "code": "OB_SPLIT_NO_PREVIOUS_YEAR"}
    no_ib = await _books(session, linked=False)
    assert await no_ib.split() == {"ok": False, "code": "OB_CORRECT_NO_EXISTING"}

  @pytest.mark.parametrize(
    ("message", "sqlstate", "expected"),
    [
      ("Perioden är stängd eller låst: använd rättelseverifikat (storno).", "P0001", {"code": "OB_SPLIT_PERIOD_LOCKED"}),
      ("Kontot 1470 finns inte i kontoplanen.", "P0001", {"code": "OB_SPLIT_REFUSED", "messageSv": "Kontot 1470 finns inte i kontoplanen."}),
      ("Räkenskapsåret har ett bokslut.", "P0001", {"code": "OB_CORRECT_YEAR_END_EXISTS"}),
      ("unauthorized", "42501", {"code": "FORBIDDEN"}),
    ],
  )
  async def test_answers_the_engines_refusals_as_its_own(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, message: str, sqlstate: str, expected: dict[str, Any]
  ) -> None:
    books = await _books(session)
    _refuse(monkeypatch, message, sqlstate)
    assert await books.split() == {"ok": False, **expected}

  async def test_leaves_an_ib_split_with_other_amounts_alone(self, session: AsyncSession, rattelser: list[Any]) -> None:
    ib = (Line("1470", debit_amount=1800, dimensions={"6": "P1"}), Line("1470", debit_amount=300), Line("2081", credit_amount=2100))
    data = (await (await _books(session, ib=ib)).split())["data"]
    assert (data["applied"], data["accounts_changed"]) == (False, [])
    assert data["accounts_skipped"] == [{"account_number": "1470", "reason": "existing_split"}]
    assert rattelser == []


PROJECTS = [f"P{number:03d}" for number in range(1, 151)]
SPLIT_150 = {**dict.fromkeys(PROJECTS, 100), "": 5000}


@pytest.mark.asyncio
class TestOver100Lines:
  async def _large(self, session: AsyncSession) -> Books:
    before = (*(Line("1470", debit_amount=100, dimensions={"6": code}) for code in PROJECTS), Line("1930", credit_amount=15000))
    return await _books(session, ib=(Line("1470", debit_amount=20000), Line("2081", credit_amount=20000)), before=before)

  async def test_takes_two_calls_the_second_striking_only_the_remainder(self, session: AsyncSession, rattelser: list[Any]) -> None:
    books = await self._large(session)
    [untagged] = await books.lines()
    data = (await books.split())["data"]
    assert (data["applied"], data["accounts_changed"], data["lines_struck"], data["lines_added"]) == (True, ["1470"], 2, 152)
    assert len(data["rattelse_log_ids"]) == 2
    [first, second] = rattelser
    assert (first[2], len(first[3])) == ([untagged["id"]], 100)
    struck = await books.run("SELECT struck_lines FROM journal_entry_rattelse_log WHERE id = :log", log=data["rattelse_log_ids"][1])
    [remainder] = struck.scalar_one()
    assert ([UUID(remainder["id"])], remainder["dimensions"], len(second[3])) == (second[2], {}, 52)
    assert _nets(await books.lines()) == SPLIT_150

    assert (await books.split())["data"]["applied"] is False
    assert len(rattelser) == 2

  async def test_reports_what_stands_when_a_call_fails_and_a_rerun_finishes_it(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, rattelser: list[Any]
  ) -> None:
    books = await self._large(session)
    with monkeypatch.context() as patch:
      _refuse(patch, "canceling statement due to statement timeout", "57014", call=2)
      first = await books.split()
    assert (first["ok"], first["code"], first["details"]["accounts_changed"]) == (False, "OB_SPLIT_FAILED", ["1470"])
    [log_id] = first["details"]["rattelse_log_ids"]
    assert first["partialPostedIds"] == {"journal_entry_id": str(books.ib), "rattelse_log_ids": log_id, "accounts_changed": "1470"}
    between = await books.lines()
    assert (len(between), _sum(between)) == (100, 20000)

    [account] = (await books.preview())["accounts"]
    assert _skip(account) == ("change", None)
    rattelser.clear()
    data = (await books.split())["data"]
    assert (data["applied"], data["lines_struck"], data["lines_added"]) == (True, 1, 52)
    [(_, _, strike, _, _)] = rattelser
    assert len(strike) == 1
    assert _nets(await books.lines()) == SPLIT_150

  async def test_reports_what_stands_when_the_year_is_locked_between_the_calls(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    books = await self._large(session)
    _refuse(monkeypatch, "Perioden är stängd eller låst: använd rättelseverifikat (storno).", call=2)
    outcome = await books.split()
    assert (outcome["ok"], outcome["code"]) == (False, "OB_SPLIT_PERIOD_LOCKED")
    assert outcome["partialPostedIds"]["journal_entry_id"] == str(books.ib)
    assert outcome["partialPostedIds"]["rattelse_log_ids"]

  async def test_stops_when_the_ib_changed_under_it(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, rattelser: list[Any]) -> None:
    """Python only: the TS had no case for a line edited between the plan and an account's first step."""
    from api.sie.opening_balance import split_per_project

    books = await _books(session)
    load = split_per_project._load

    async def edited(*args: Any) -> Any:
      loaded = await load(*args)
      assert loaded is not None
      preview, lines = loaded
      return preview, [line | {"id": str(uuid4())} for line in lines]

    monkeypatch.setattr(split_per_project, "_load", edited)
    outcome = await books.split()
    assert (outcome["ok"], outcome["code"], rattelser) == (False, "OB_SPLIT_PROPOSAL_CHANGED", [])
