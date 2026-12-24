"""Port of src/lib/invoices/__tests__/match-log.test.ts (3 cases) and match-log-awaited.test.ts (2 cases):
payment_match_log is the append-only trail of every match, unmatch and suggestion (api.invoices.match_log).

The TS faked the insert's answer; here the row lands in Postgres, and the refused insert is one the action CHECK really
refuses. The TS scanned its sources for a call that is not awaited (it raced the response on Vercel); a coroutine that
is not awaited never runs at all in Python, so the same scan guards the same row."""

import ast
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import api
import pytest
import pytest_asyncio
from api.invoices.match_log import log_match_event
from api.models.user import User
from api.tests.fixtures.pg import insert_transaction
from api.tests.invoicing.conftest import insert_invoice
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

EVENT = "payment match audit row not written"


async def logged(session: AsyncSession, transaction_id: Any) -> list[tuple[Any, ...]]:
  rows = await session.execute(
    text("SELECT user_id, action, invoice_id, match_confidence, match_method FROM payment_match_log WHERE transaction_id = :t"), {"t": transaction_id}
  )
  return [tuple(row) for row in rows.all()]


@pytest.mark.asyncio
class TestLogMatchEvent:
  @pytest_asyncio.fixture
  async def transaction_id(self, session: AsyncSession, company: UUID, user: User) -> UUID:
    return await insert_transaction(session, company, user.id)

  async def test_writes_the_audit_row_and_logs_nothing_when_it_lands(self, session: AsyncSession, company: UUID, user: User, transaction_id: UUID) -> None:
    invoice_id = await insert_invoice(session, company, user.id)
    with capture_logs() as logs:
      await log_match_event(session, user.id, transaction_id, "matched", {"invoiceId": invoice_id, "matchConfidence": 1, "matchMethod": "manual"})
    assert await logged(session, transaction_id) == [(user.id, "matched", invoice_id, 1, "manual")]
    assert logs == []

  async def test_records_a_match_booked_without_a_person(self, session: AsyncSession, user: User, transaction_id: UUID) -> None:
    # Port-only: 'auto_matched' is in the action CHECK, so the debit of a bank payment order leaves its row.
    await log_match_event(session, user.id, transaction_id, "auto_matched")
    assert [row[1] for row in await logged(session, transaction_id)] == ["auto_matched"]

  async def test_reports_a_refused_insert_and_leaves_the_transaction_usable(self, session: AsyncSession, user: User, transaction_id: UUID) -> None:
    with capture_logs() as logs:
      await log_match_event(session, user.id, transaction_id, "no_such_action")
    assert [(e["event"], e["log_level"], e["transactionId"], e["action"], e["code"]) for e in logs] == [
      (EVENT, "error", str(transaction_id), "no_such_action", "23514")
    ]
    assert "payment_match_log_action_check" in logs[0]["message"]
    assert await logged(session, transaction_id) == []

  async def test_never_throws_and_reports_a_thrown_insert_too(self) -> None:
    class Broken:
      def begin_nested(self) -> Any:
        raise RuntimeError("connection is gone")

    with capture_logs() as logs:
      await log_match_event(Broken(), uuid4(), "tx-1", "unmatched")  # type: ignore[arg-type]
    assert [(e["event"], e["log_level"], e["transactionId"], e["action"]) for e in logs] == [(EVENT, "error", "tx-1", "unmatched")]


def _calls(tree: ast.AST) -> tuple[int, list[int]]:
  """How often log_match_event is called, and the lines of the calls that are neither awaited nor returned."""
  kept = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Await | ast.Return)}
  calls = [
    node
    for node in ast.walk(tree)
    if isinstance(node, ast.Call) and (node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)) == "log_match_event"
  ]
  return len(calls), [node.lineno for node in calls if id(node) not in kept]


class TestLogMatchEventCallSites:
  SRC = Path(api.__file__).parent

  def scan(self) -> dict[str, tuple[int, list[int]]]:
    found: dict[str, tuple[int, list[int]]] = {}
    for path in self.SRC.rglob("*.py"):
      if "tests" in path.relative_to(self.SRC).parts or "log_match_event(" not in (source := path.read_text()):
        continue
      count, unawaited = _calls(ast.parse(source))
      if count:
        found[str(path.relative_to(self.SRC))] = (count, unawaited)
    return found

  def test_finds_the_call_sites_it_guards(self) -> None:
    assert len(self.scan()) > 5

  def test_awaits_every_log_match_event_so_the_audit_row_lands_before_the_response(self) -> None:
    assert [f"{path}:{line}" for path, (_, lines) in self.scan().items() for line in lines] == []
