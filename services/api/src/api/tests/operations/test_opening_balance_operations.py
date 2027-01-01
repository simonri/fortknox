"""The opening balance operations run their services (src/lib/operations/opening-balances.ts). Accounted tests them through its doors, whose
test files come with the v1 routes and the MCP tools (public_api, mcp); what each operation says of itself and accepts is pinned to Accounted
in tests/parity/agent/test_parity_agent_api09_part1.py."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.operations import opening_balances
from api.operations.opening_balances import (
  OPENING_BALANCES_CORRECT,
  OPENING_BALANCES_SET_MANUAL,
  OPENING_BALANCES_SPLIT_PER_PROJECT,
  OPENING_BALANCES_SPLIT_PREVIEW,
)
from api.tests.fixtures.pg import Line, Seeded, insert_company_member, insert_fiscal_period, insert_posted_journal_entry, insert_user, seed_company
from api.tests.operations.door import Door
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LINES: list[dict[str, Any]] = [
  {"account_number": "1930", "amount": 1000.5},
  {"account_number": "1510", "debit_amount": 200, "credit_amount": 0},
  {"account_number": "2440", "amount": 0},
  {"account_number": "2081", "amount": -1200.5},
]


class Desk(Door):
  def __init__(self, session: AsyncSession, seeded: Seeded) -> None:
    super().__init__(session, seeded.company_id, seeded.user_id)
    self.seeded = seeded
    self.year = {"fiscal_period_id": str(seeded.fiscal_period_id)}

  async def booked(self, entry_id: str) -> list[tuple[Any, ...]]:
    rows = await self.session.execute(
      text("SELECT account_number, debit_amount, credit_amount, dimensions FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY sort_order, id"),
      {"e": entry_id},
    )
    return [tuple(row) for row in rows]

  async def entries(self) -> int:
    return (await self.session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": self.company_id})).scalar_one()

  async def linked_ib(self, year: UUID | str) -> str | None:
    found = (await self.session.execute(text("SELECT opening_balance_entry_id FROM fiscal_periods WHERE id = :p"), {"p": year})).scalar_one()
    return str(found) if found else None


@pytest_asyncio.fixture
async def desk(session: AsyncSession) -> Desk:
  return Desk(session, await seed_company(session))


class TestSetManual:
  async def test_books_the_lines_one_side_each_and_links_the_year(self, desk: Desk) -> None:
    outcome = await desk.call(OPENING_BALANCES_SET_MANUAL, {**desk.year, "lines": LINES})
    assert (outcome.ok, outcome.created) == (True, True)
    data = outcome.data
    assert (data["voucher_series"], data["voucher_number"], data["entry_date"]) == ("A", 1, "2026-01-01")
    assert (data["lines_created"], data["total_debit"], data["total_credit"]) == (3, 1200.5, 1200.5)
    assert await desk.linked_ib(desk.seeded.fiscal_period_id) == data["journal_entry_id"]
    assert [line[:3] for line in await desk.booked(data["journal_entry_id"])] == [("1930", 1000.5, 0), ("1510", 200, 0), ("2081", 0, 1200.5)]
    again = await desk.call(OPENING_BALANCES_SET_MANUAL, {**desk.year, "lines": LINES})
    assert (again.ok, again.code) == (False, "OB_PERIOD_ALREADY_HAS_BALANCES")

  async def test_rounds_each_line_to_the_ore(self, desk: Desk) -> None:
    # A signed credit rounds before it loses its sign: -1.005 is -1.00, where 1.005 is 1.01.
    lines = [{"account_number": "1930", "debit_amount": 1.005}, {"account_number": "2081", "amount": -1.005}, {"account_number": "2099", "amount": -0.01}]
    data = (await desk.call(OPENING_BALANCES_SET_MANUAL, {**desk.year, "lines": lines})).data
    assert (data["total_debit"], data["total_credit"]) == (1.01, 1.01)

  async def test_a_dry_run_previews_and_writes_nothing(self, desk: Desk) -> None:
    outcome = await desk.call(OPENING_BALANCES_SET_MANUAL, {**desk.year, "lines": LINES}, dry_run=True)
    assert (outcome.ok, outcome.dry_run, outcome.preview["total_debit"]) == (True, True, 1200.5)
    assert (await desk.entries(), await desk.linked_ib(desk.seeded.fiscal_period_id)) == (0, None)

  @pytest.mark.parametrize(("account", "code"), [("3001", "OB_PNL_ACCOUNT"), ("9000", "OB_NON_BALANCE_SHEET_ACCOUNT")])
  async def test_takes_balance_sheet_accounts_only(self, desk: Desk, account: str, code: str) -> None:
    lines = [{"account_number": account, "amount": 1}, {"account_number": "2081", "amount": -1}]
    assert (await desk.call(OPENING_BALANCES_SET_MANUAL, {**desk.year, "lines": lines})).code == code


class TestCorrect:
  CORRECTED: list[dict[str, Any]] = [{"account_number": "1930", "amount": 900}, {"account_number": "2081", "amount": -900}]

  async def test_replaces_the_ib_by_storno_and_leaves_later_years_alone_unless_asked(self, desk: Desk) -> None:
    first = (await desk.call(OPENING_BALANCES_SET_MANUAL, {**desk.year, "lines": LINES})).data["journal_entry_id"]
    body = {**desk.year, "lines": self.CORRECTED}
    preview = (await desk.call(OPENING_BALANCES_CORRECT, body, dry_run=True)).preview
    assert (preview["reverses_journal_entry_id"], preview["cascade"], await desk.entries()) == (first, False, 1)

    data = (await desk.call(OPENING_BALANCES_CORRECT, body)).data
    assert (data["reversed_entry_id"], data["total_debit"], "cascade" in data) == (first, 900, False)
    assert await desk.linked_ib(desk.seeded.fiscal_period_id) == data["journal_entry_id"]
    assert (await desk.session.execute(text("SELECT status FROM journal_entries WHERE id = :e"), {"e": first})).scalar_one() == "reversed"

  async def test_carries_the_change_into_the_next_year_when_asked(self, desk: Desk) -> None:
    await desk.call(OPENING_BALANCES_SET_MANUAL, {**desk.year, "lines": LINES})
    later = await insert_fiscal_period(desk.session, desk.user_id, desk.company_id, period_start=date(2027, 1, 1), period_end=date(2027, 12, 31), name="2027")
    await desk.call(OPENING_BALANCES_SET_MANUAL, {"fiscal_period_id": str(later), "lines": LINES})
    data = (await desk.call(OPENING_BALANCES_CORRECT, {**desk.year, "lines": self.CORRECTED, "cascade": True})).data
    assert ([year["fiscal_period_id"] for year in data["cascade"]["corrected"]], data["cascade"]["skipped"]) == ([str(later)], [])
    assert await desk.linked_ib(later) == data["cascade"]["corrected"][0]["journal_entry_id"]

  async def test_is_for_owners_and_admins_and_needs_an_ib_and_balance_sheet_accounts(self, desk: Desk) -> None:
    body = {**desk.year, "lines": self.CORRECTED}
    assert (await desk.call(OPENING_BALANCES_CORRECT, body)).code == "OB_CORRECT_NO_EXISTING"
    await desk.call(OPENING_BALANCES_SET_MANUAL, {**desk.year, "lines": LINES})
    memorandum = [{"account_number": "9000", "amount": 1}, {"account_number": "2081", "amount": -1}]
    assert (await desk.call(OPENING_BALANCES_CORRECT, {**body, "lines": memorandum})).code == "OB_NON_BALANCE_SHEET_ACCOUNT"
    member = await insert_user(desk.session)
    await insert_company_member(desk.session, desk.company_id, member, "member")
    assert (await Door(desk.session, desk.company_id, member).call(OPENING_BALANCES_CORRECT, body, dry_run=True)).code == "FORBIDDEN"


async def _project_year(desk: Desk, *, registered: str = "P1") -> str:
  """2025 ended with 1300 on P1 in 1470; 2026 opened with one untagged line of 2100. The IB verifikat. The registry holds `registered`."""
  session, seeded = desk.session, desk.seeded
  params = {"c": seeded.company_id, "u": seeded.user_id}
  await session.execute(
    text("""
      INSERT INTO dimensions (company_id, sie_dim_no, name, resets_annually, is_system, sort_order)
      VALUES (:c, 6, 'Projekt', false, true, 20) ON CONFLICT (company_id, sie_dim_no) DO NOTHING
    """),
    params,
  )
  await session.execute(
    text("""
      INSERT INTO dimension_values (company_id, dimension_id, code, name)
      SELECT :c, id, :code, 'Kv. Eken' FROM dimensions WHERE company_id = :c AND sie_dim_no = 6
    """),
    {**params, "code": registered},
  )
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
      VALUES (:u, :c, '1470', 'Pågående arbeten', 1, 'asset', 'debit') ON CONFLICT DO NOTHING
    """),
    params,
  )
  before = await insert_fiscal_period(session, seeded.user_id, seeded.company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
  closing = (Line("1470", debit_amount=1300, dimensions={"6": "P1"}), Line("1930", credit_amount=1300))
  await insert_posted_journal_entry(session, Seeded(seeded.user_id, seeded.company_id, before), voucher_number=1, lines=closing, entry_date=date(2025, 12, 31))
  lines = [{"account_number": "1470", "amount": 2100}, {"account_number": "2081", "amount": -2100}]
  return (await desk.call(OPENING_BALANCES_SET_MANUAL, {**desk.year, "lines": lines})).data["journal_entry_id"]


class TestSplitPerProject:
  async def test_the_previewed_split_is_booked_in_the_same_verifikat(self, desk: Desk) -> None:
    ib = await _project_year(desk)
    preview = (await desk.call(OPENING_BALANCES_SPLIT_PREVIEW, desk.year)).data
    assert (preview["can_apply"], preview["blocked"], preview["accounts_to_change"], preview["changed_amount_sek"]) == (True, None, 1, 2100)
    [account] = preview["accounts"]
    assert [(line["amount"], line["dimensions"]) for line in account["proposed_lines"]] == [(1300, {"6": "P1"}), (800, {})]

    dry = await desk.call(OPENING_BALANCES_SPLIT_PER_PROJECT, desk.year, dry_run=True)
    assert (dry.dry_run, dry.preview["fingerprint"]) == (True, preview["fingerprint"])
    stage = OPENING_BALANCES_SPLIT_PER_PROJECT.mcp and OPENING_BALANCES_SPLIT_PER_PROJECT.mcp.stage
    assert stage
    assert stage.pin_params
    pinned = stage.pin_params(desk.year, dry.preview)

    applied = (await desk.call(OPENING_BALANCES_SPLIT_PER_PROJECT, pinned)).data
    assert (applied["journal_entry_id"], applied["applied"], applied["accounts_changed"]) == (ib, True, ["1470"])
    assert (applied["lines_struck"], applied["lines_added"], len(applied["rattelse_log_ids"])) == (1, 2, 1)
    assert sorted(line[1:] for line in await desk.booked(ib) if line[0] == "1470") == [(800, 0, {}), (1300, 0, {"6": "P1"})]

    done = await desk.call(OPENING_BALANCES_SPLIT_PER_PROJECT, desk.year)
    assert (done.ok, done.data["applied"]) == (True, False)
    nothing = await desk.call(OPENING_BALANCES_SPLIT_PER_PROJECT, desk.year, dry_run=True)
    assert (nothing.ok, nothing.code, nothing.details["accounts_skipped"]) == (False, "OB_SPLIT_NOTHING_TO_DO", [])

  async def test_a_split_that_changed_since_it_was_read_is_refused(self, desk: Desk) -> None:
    ib = await _project_year(desk)
    refused = await desk.call(OPENING_BALANCES_SPLIT_PER_PROJECT, {**desk.year, "expected_fingerprint": "old"})
    assert (refused.ok, refused.code) == (False, "OB_SPLIT_PROPOSAL_CHANGED")
    assert len(await desk.booked(ib)) == 2

  async def test_a_project_the_registry_lacks_is_named_in_the_refusal(self, desk: Desk) -> None:
    await _project_year(desk, registered="P9")
    preview = (await desk.call(OPENING_BALANCES_SPLIT_PREVIEW, desk.year)).data
    assert (preview["can_apply"], preview["unresolved_dimensions"][0]["code"]) == (False, "P1")
    refused = await desk.call(OPENING_BALANCES_SPLIT_PER_PROJECT, desk.year)
    assert (refused.code, refused.message_sv) == ("OB_SPLIT_DIMENSION_UNRESOLVED", preview["blocked"]["message_sv"])
    assert refused.details["unresolved"][0]["code"] == "P1"

  async def test_a_failure_after_a_booked_part_names_what_stands(self, desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    stands = {"journal_entry_id": "ib", "accounts_changed": "1470"}

    async def half(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
      return {"ok": False, "code": "OB_SPLIT_FAILED", "details": {"accounts_changed": ["1470"]}, "partialPostedIds": stands}

    monkeypatch.setattr(opening_balances, "split_opening_balances_per_project", half)
    failed = await desk.call(OPENING_BALANCES_SPLIT_PER_PROJECT, desk.year)
    assert (failed.ok, failed.code, failed.details, failed.partial_posted_ids) == (False, "OB_SPLIT_FAILED", {"accounts_changed": ["1470"]}, stands)

  async def test_an_unknown_year_is_not_found(self, desk: Desk) -> None:
    for operation in (OPENING_BALANCES_SPLIT_PREVIEW, OPENING_BALANCES_SPLIT_PER_PROJECT):
      assert (await desk.call(operation, {"fiscal_period_id": str(uuid4())})).code == "OB_PERIOD_NOT_FOUND"
