"""The dimension operations run their services (src/lib/operations/dimensions.ts, dimension-rules.ts, dimension-retag.ts). Accounted tests
them through its doors, whose test files come with the v1 routes and the MCP tools (public_api.api.01, mcp.api.04); what each operation
says of itself and accepts is pinned to Accounted in tests/parity/agent/test_parity_agent_api07_part2.py."""

from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.common.logger import create_logger
from api.common.zod import parse, zod_output
from api.operations.dimension_retag import DIMENSIONS_RETAG_LINES, DIMENSIONS_RETAG_LOG
from api.operations.dimension_rules import DIMENSION_RULES_CREATE, DIMENSION_RULES_DELETE, DIMENSION_RULES_LIST, DIMENSION_RULES_UPDATE
from api.operations.dimensions import DIMENSIONS_CREATE, DIMENSIONS_DELETE, DIMENSIONS_LIST, DIMENSIONS_UPDATE
from api.operations.types import Operation, OperationContext, OperationOutcome
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, seed_company
from pydantic_core import to_jsonable_python
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Desk:
  def __init__(self, session: AsyncSession, seeded: Seeded) -> None:
    self.session, self.seeded = session, seeded
    self.vouchers = 0

  async def run(self, operation: Operation, body: dict[str, Any] | None = None, *, dry_run: bool = False) -> OperationOutcome:
    """As a door runs it: the input parsed, then the operation."""
    ctx = OperationContext(session=self.session, company_id=self.seeded.company_id, user_id=self.seeded.user_id, log=create_logger("test"))
    return await operation.run(ctx, zod_output(parse(operation.input, body or {})), dry_run=dry_run)

  async def answer(self, operation: Operation, body: dict[str, Any] | None = None) -> Any:
    """What the operation answers, held to its output as the door writes it."""
    outcome = await self.run(operation, body)
    assert outcome.ok, outcome
    answered = to_jsonable_python(outcome.data)
    parse(operation.output, answered)
    return answered

  async def dimension(self, sie_dim_no: int) -> Any:
    return next(d for d in (await self.answer(DIMENSIONS_LIST))["dimensions"] if d["sie_dim_no"] == sie_dim_no)

  async def add_value(self, sie_dim_no: int, code: str) -> str:
    dimension = await self.dimension(sie_dim_no)
    value_id = uuid4()
    await self.session.execute(
      text("INSERT INTO dimension_values (id, company_id, dimension_id, code, name) VALUES (:id, :c, :d, :code, :code)"),
      {"id": value_id, "c": self.seeded.company_id, "d": dimension["id"], "code": code},
    )
    return str(value_id)

  async def post(self, **dimensions: str) -> tuple[str, str]:
    """A posted verifikat with the tags (d6=...) on its cost line: the entry and that line."""
    self.vouchers += 1
    lines = (Line("4010", debit_amount=100, dimensions={key[1:]: code for key, code in dimensions.items()}), Line("1930", credit_amount=100))
    entry_id = await insert_posted_journal_entry(self.session, self.seeded, voucher_number=self.vouchers, lines=lines)
    line_id = (
      await self.session.execute(text("SELECT id FROM journal_entry_lines WHERE journal_entry_id = :e AND account_number = '4010'"), {"e": entry_id})
    ).scalar_one()
    return str(entry_id), str(line_id)

  async def tags(self, line_id: str) -> dict[str, str]:
    return (await self.session.execute(text("SELECT dimensions FROM journal_entry_lines WHERE id = :id"), {"id": line_id})).scalar_one()

  async def lock_the_year(self) -> None:
    await self.session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": self.seeded.fiscal_period_id})


@pytest_asyncio.fixture
async def desk(session: AsyncSession) -> Desk:
  seeded = await seed_company(session)
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (company_id, user_id, account_number, account_name, account_class, account_group, account_type, normal_balance)
      VALUES (:c, :u, '4010', 'Inköp', 4, '40', 'expense', 'debit') ON CONFLICT DO NOTHING
    """),
    {"c": seeded.company_id, "u": seeded.user_id},
  )
  return Desk(session, seeded)


class TestTheRegistry:
  async def test_list_answers_the_system_dimensions_with_their_values(self, desk: Desk) -> None:
    await desk.add_value(6, "P001")
    dimensions = (await desk.answer(DIMENSIONS_LIST))["dimensions"]
    assert [(d["sie_dim_no"], [v["code"] for v in d["values"]]) for d in dimensions] == [(1, []), (6, ["P001"])]

  async def test_create_takes_the_next_free_number_and_a_dry_run_writes_nothing(self, desk: Desk) -> None:
    assert (await desk.run(DIMENSIONS_CREATE, {"name": "Avdelning"}, dry_run=True)).dry_run is True
    assert len((await desk.answer(DIMENSIONS_LIST))["dimensions"]) == 2
    created = (await desk.answer(DIMENSIONS_CREATE, {"name": "Avdelning"}))["dimension"]
    assert (created["sie_dim_no"], created["name"], created["resets_annually"], created["is_system"]) == (20, "Avdelning", True, False)
    assert (await desk.run(DIMENSIONS_CREATE, {"name": "Kund", "sie_dim_no": 20})).code == "DIMENSION_NUMBER_TAKEN"

  async def test_update_changes_only_what_was_sent(self, desk: Desk) -> None:
    created = (await desk.answer(DIMENSIONS_CREATE, {"name": "Avdelning"}))["dimension"]
    body = {"dimension_id": created["id"], "is_active": False}
    assert (await desk.run(DIMENSIONS_UPDATE, body, dry_run=True)).dry_run is True
    assert (await desk.dimension(20))["is_active"] is True
    assert await desk.answer(DIMENSIONS_UPDATE, body) == {**created, "is_active": False}
    assert (await desk.run(DIMENSIONS_UPDATE, {**body, "dimension_id": str(uuid4())})).code == "DIMENSION_NOT_FOUND"

  async def test_delete_removes_a_dimension_nobody_has_booked_on(self, desk: Desk) -> None:
    created = (await desk.answer(DIMENSIONS_CREATE, {"name": "Avdelning"}))["dimension"]
    ref = {"dimension_id": created["id"]}
    assert (await desk.run(DIMENSIONS_DELETE, ref, dry_run=True)).dry_run is True
    assert (await desk.dimension(20))["id"] == created["id"]
    assert await desk.answer(DIMENSIONS_DELETE, ref) == {"deleted": True, **ref}
    assert len((await desk.answer(DIMENSIONS_LIST))["dimensions"]) == 2
    assert (await desk.run(DIMENSIONS_DELETE, {"dimension_id": (await desk.dimension(6))["id"]})).code == "DIMENSION_SYSTEM_DELETE"


class TestTheRules:
  async def test_a_rule_is_created_listed_changed_and_deleted(self, desk: Desk) -> None:
    body = {"account_number": "4010", "dimension_id": (await desk.dimension(6))["id"], "rule_type": "required"}
    assert (await desk.run(DIMENSION_RULES_CREATE, body, dry_run=True)).dry_run is True
    assert await desk.answer(DIMENSION_RULES_LIST) == {"rules": []}

    rule = (await desk.answer(DIMENSION_RULES_CREATE, body))["rule"]
    assert (rule["account_number"], rule["sie_dim_no"], rule["rule_type"], rule["value_id"], rule["is_active"]) == ("4010", 6, "required", None, True)
    assert (await desk.run(DIMENSION_RULES_CREATE, body)).code == "DIMENSION_RULE_EXISTS"
    assert await desk.answer(DIMENSION_RULES_LIST, {"account_number": "4010"}) == {"rules": [rule]}
    assert await desk.answer(DIMENSION_RULES_LIST, {"account_number": "4011"}) == {"rules": []}

    ref = {"account_dimension_rule_id": rule["account_dimension_rule_id"]}
    value_id = await desk.add_value(6, "P001")
    changes = {**ref, "rule_type": "fixed", "value_id": value_id}
    assert (await desk.run(DIMENSION_RULES_UPDATE, changes, dry_run=True)).dry_run is True
    assert await desk.answer(DIMENSION_RULES_LIST) == {"rules": [rule]}
    changed = (await desk.answer(DIMENSION_RULES_UPDATE, changes))["rule"]
    assert changed == {**rule, "rule_type": "fixed", "value_id": value_id, "value_code": "P001", "value_name": "P001"}

    assert (await desk.run(DIMENSION_RULES_DELETE, ref, dry_run=True)).dry_run is True
    assert await desk.answer(DIMENSION_RULES_LIST) == {"rules": [changed]}
    assert await desk.answer(DIMENSION_RULES_DELETE, ref) == {"deleted": True, **ref}
    assert await desk.answer(DIMENSION_RULES_LIST) == {"rules": []}
    for operation, missing in ((DIMENSION_RULES_DELETE, ref), (DIMENSION_RULES_UPDATE, {**ref, "is_active": True})):
      assert (await desk.run(operation, missing)).code == "DIMENSION_RULE_NOT_FOUND"


class TestRetagging:
  REASON = "Projektet saknades på fakturan"

  async def test_merges_by_default_and_logs_the_change(self, desk: Desk) -> None:
    for number, code in ((1, "KS01"), (6, "P001")):
      await desk.add_value(number, code)
    entry_id, line_id = await desk.post(d1="KS01")
    body = {"line_ids": [line_id], "dimensions": {"6": "P001"}, "reason": self.REASON}
    preview = (await desk.run(DIMENSIONS_RETAG_LINES, body, dry_run=True)).preview
    assert (preview["taggable_lines"], preview["lines"][0]["dimensions_after"]) == (1, {"1": "KS01", "6": "P001"})
    assert await desk.tags(line_id) == {"1": "KS01"}

    answered = await desk.answer(DIMENSIONS_RETAG_LINES, body)
    expected = {"outcome": "complete", "retagged": 1, "unchanged": 0, "failed_count": 0, "failed_by_reason": [], "failed": [], "mode": "merge"}
    assert answered == expected
    assert await desk.tags(line_id) == {"1": "KS01", "6": "P001"}

    assert (await desk.answer(DIMENSIONS_RETAG_LINES, {**body, "mode": "replace"}))["mode"] == "replace"
    assert await desk.tags(line_id) == {"6": "P001"}

    log = await desk.answer(DIMENSIONS_RETAG_LOG, {"journal_entry_id": entry_id, "line_id": line_id})
    assert (log["count"], log["total_count"], log["has_more"]) == (2, 2, False)
    changes = [(row["old_dimensions"], row["new_dimensions"]) for row in log["entries"]]
    assert sorted(changes, key=str) == sorted(
      [({"1": "KS01"}, {"1": "KS01", "6": "P001"}), ({"1": "KS01", "6": "P001"}, {"6": "P001"})],
      key=str,
    )
    assert {(row["actor"], row["reason"]) for row in log["entries"]} == {(str(desk.seeded.user_id), self.REASON)}
    page = await desk.answer(DIMENSIONS_RETAG_LOG, {"limit": "1"})
    assert (page["count"], page["has_more"], page["next_offset"]) == (1, True, 1)
    assert (await desk.answer(DIMENSIONS_RETAG_LOG, {"line_id": str(uuid4())}))["entries"] == []

  async def test_a_line_left_untagged_makes_the_answer_partial(self, desk: Desk) -> None:
    await desk.add_value(6, "P001")
    _, line_id = await desk.post()
    missing = str(uuid4())
    answered = await desk.answer(DIMENSIONS_RETAG_LINES, {"line_ids": [line_id, missing], "dimensions": {"6": "P001"}, "reason": self.REASON})
    assert (answered["outcome"], answered["retagged"], answered["failed_count"]) == ("partial", 1, 1)
    assert [(failed["line_id"], failed["reason"]) for failed in answered["failed"]] == [(missing, "line_not_found")]
    assert [(group["reason"], group["lines"]) for group in answered["failed_by_reason"]] == [("line_not_found", 1)]

  async def test_no_line_retagged_is_a_failure_naming_the_first_error(self, desk: Desk) -> None:
    await desk.add_value(6, "P001")
    _, line_id = await desk.post()
    await desk.lock_the_year()
    body = {"line_ids": [line_id], "dimensions": {"6": "P001"}, "reason": self.REASON}
    assert (await desk.run(DIMENSIONS_RETAG_LINES, body, dry_run=True)).preview["taggable_lines"] == 0
    refused = await desk.run(DIMENSIONS_RETAG_LINES, body)
    assert (refused.ok, refused.code) == (False, "DIMENSION_RETAG_FAILED")
    assert (refused.details["failed_count"], refused.details["failed"][0]["reason"]) == (1, "period_locked")
    assert refused.details["failed_by_reason"][0]["date_from"] == "2026-06-01"
    assert refused.message_sv == f"Ingen rad kunde taggas om (1 rader misslyckades). Första felet: {refused.details['failed'][0]['error']}"
    assert await desk.tags(line_id) == {}
