"""The expense claim operations run their service (src/lib/operations/expense-claims.ts). Accounted tests them through its doors, whose
test files come with the v1 routes and the MCP tools (public_api.api.01, mcp.api.04); what each operation says of itself and accepts is
pinned to Accounted in tests/parity/agent/test_parity_agent_api07_part3.py."""

from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.common.zod import parse, zod_output
from api.operations.expense_claims import (
  EXPENSE_CLAIMS_CREATE,
  EXPENSE_CLAIMS_DELETE,
  EXPENSE_CLAIMS_GET,
  EXPENSE_CLAIMS_LIST,
  EXPENSE_CLAIMS_RECORD_PAYOUT,
  TRANSACTIONS_MATCH_EXPENSE_PAYOUT,
)
from api.operations.types import Operation, OperationContext, OperationOutcome
from api.public_v1 import service as public_v1
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.documents.conftest import fake_while_stubbed
from api.tests.fixtures.pg import Seeded, insert_transaction, seed_company
from pydantic_core import to_jsonable_python
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CLAIM = {
  "description": "USB-hubb",
  "expense_date": "2026-06-01",
  "amount": 500,
  "vat_amount": 100,
  "expense_account": "5410",
  "claimant_name": "Anna Svensson",
  "employee_id": None,
}


@pytest.fixture(autouse=True)
def cursor_codec(monkeypatch: pytest.MonkeyPatch) -> None:
  """The v1 cursor codec while public_api's stubs: these cases read one page."""
  fake_while_stubbed(monkeypatch, public_v1, "decode_default_cursor", lambda cursor: None)
  fake_while_stubbed(monkeypatch, public_v1, "encode_default_cursor", lambda row: f"after {row['id']}")


class Desk:
  def __init__(self, session: AsyncSession, seeded: Seeded) -> None:
    self.session, self.seeded = session, seeded

  async def run(self, operation: Operation, body: dict[str, Any] | None = None, *, dry_run: bool = False) -> OperationOutcome:
    """As a door runs it: the input parsed, then the operation."""
    ctx = OperationContext(session=self.session, company_id=self.seeded.company_id, user_id=self.seeded.user_id, log=structlog.get_logger("test"))
    return await operation.run(ctx, zod_output(parse(operation.input, body or {})), dry_run=dry_run)

  async def answer(self, operation: Operation, body: dict[str, Any] | None = None) -> Any:
    """What the operation answers, held to its output as the door writes it."""
    outcome = await self.run(operation, body)
    assert outcome.ok, outcome
    answered = to_jsonable_python(outcome.data)
    parse(operation.output, answered)
    return answered

  async def lines(self, entry_id: str) -> list[tuple[str, float, float]]:
    found = await self.session.execute(
      text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY sort_order"), {"e": entry_id}
    )
    return [(account, float(debit), float(credit)) for account, debit, credit in found]

  async def outflow(self, amount: int) -> UUID:
    return await insert_transaction(self.session, self.seeded.company_id, self.seeded.user_id, amount=amount)


@pytest_asyncio.fixture
async def desk(session: AsyncSession) -> Desk:
  seeded = await seed_company(session)
  await insert_accounts(session, seeded.company_id, seeded.user_id, "5410", "2641", "2893", "1930")
  return Desk(session, seeded)


class TestTheRegister:
  async def test_a_claim_is_registered_read_and_listed(self, desk: Desk) -> None:
    preview = (await desk.run(EXPENSE_CLAIMS_CREATE, CLAIM, dry_run=True)).preview
    assert [line["account_number"] for line in preview["verifikat"]["lines"]] == ["5410", "2641", "2893"]
    assert (await desk.answer(EXPENSE_CLAIMS_LIST))["expense_claims"] == []

    outcome = await desk.run(EXPENSE_CLAIMS_CREATE, CLAIM)
    assert (outcome.ok, outcome.created) == (True, True)
    claim = to_jsonable_python(outcome.data)
    parse(EXPENSE_CLAIMS_CREATE.output, claim)
    assert {key: claim[key] for key in ("claimant_name", "amount_sek", "vat_sek", "liability_account", "status", "employee_id")} == {
      "claimant_name": "Anna Svensson",
      "amount_sek": 500,
      "vat_sek": 100,
      "liability_account": "2893",
      "status": "registered",
      "employee_id": None,
    }
    assert await desk.lines(claim["journal_entry_id"]) == [("5410", 400, 0), ("2641", 100, 0), ("2893", 0, 500)]

    assert await desk.answer(EXPENSE_CLAIMS_GET, {"expense_claim_id": claim["expense_claim_id"]}) == claim
    assert await desk.answer(EXPENSE_CLAIMS_LIST, {"status": "registered"}) == {"expense_claims": [claim], "next_cursor": None}
    assert (await desk.answer(EXPENSE_CLAIMS_LIST, {"status": "paid"}))["expense_claims"] == []
    assert (await desk.run(EXPENSE_CLAIMS_GET, {"expense_claim_id": str(uuid4())})).code == "EXPENSE_CLAIM_NOT_FOUND"

  async def test_the_list_pages(self, desk: Desk) -> None:
    for _ in range(2):
      await desk.answer(EXPENSE_CLAIMS_CREATE, CLAIM)
    page = await desk.answer(EXPENSE_CLAIMS_LIST, {"limit": "1"})
    assert page["next_cursor"] == f"after {page['expense_claims'][0]['expense_claim_id']}"

  async def test_delete_reverses_the_verifikat_and_removes_the_claim(self, desk: Desk) -> None:
    claim = await desk.answer(EXPENSE_CLAIMS_CREATE, CLAIM)
    ref = {"expense_claim_id": claim["expense_claim_id"]}
    assert (await desk.run(EXPENSE_CLAIMS_DELETE, ref, dry_run=True)).preview["action"] == "storno"
    assert (await desk.answer(EXPENSE_CLAIMS_GET, ref)) == claim
    deleted = await desk.answer(EXPENSE_CLAIMS_DELETE, ref)
    assert deleted == {"deleted": True, **ref, "reversal_entry_id": deleted["reversal_entry_id"]}
    assert await desk.lines(deleted["reversal_entry_id"]) == [("5410", 0, 400), ("2641", 0, 100), ("2893", 500, 0)]
    assert (await desk.run(EXPENSE_CLAIMS_DELETE, ref)).code == "EXPENSE_CLAIM_NOT_FOUND"


class TestTheRepayment:
  async def test_a_payout_books_the_liability_against_the_bank_and_marks_the_claims_paid(self, desk: Desk) -> None:
    claims = [(await desk.answer(EXPENSE_CLAIMS_CREATE, CLAIM))["expense_claim_id"] for _ in range(2)]
    body = {"claim_ids": claims, "payout_date": "2026-06-05", "cash_account": "1930"}
    assert (await desk.run(EXPENSE_CLAIMS_RECORD_PAYOUT, body, dry_run=True)).preview["total_sek"] == 1000
    assert len((await desk.answer(EXPENSE_CLAIMS_LIST, {"status": "registered"}))["expense_claims"]) == 2

    payout = await desk.answer(EXPENSE_CLAIMS_RECORD_PAYOUT, body)
    assert (payout["total_sek"], payout["claim_count"]) == (1000, 2)
    assert await desk.lines(payout["journal_entry_id"]) == [("2893", 1000, 0), ("1930", 0, 1000)]
    paid = (await desk.answer(EXPENSE_CLAIMS_LIST, {"status": "paid"}))["expense_claims"]
    assert {claim["payout_batch_id"] for claim in paid} == {payout["batch_id"]}
    assert (await desk.run(EXPENSE_CLAIMS_RECORD_PAYOUT, body)).code == "EXPENSE_PAYOUT_ALREADY_PAID"

  async def test_a_bank_outflow_is_booked_as_the_repayment_it_is(self, desk: Desk) -> None:
    claim = (await desk.answer(EXPENSE_CLAIMS_CREATE, CLAIM))["expense_claim_id"]
    wrong = {"transaction_id": str(await desk.outflow(-499)), "claim_ids": [claim]}
    assert (await desk.run(TRANSACTIONS_MATCH_EXPENSE_PAYOUT, wrong)).code == "EXPENSE_PAYOUT_MATCH_AMOUNT"

    body = {"transaction_id": str(await desk.outflow(-500)), "claim_ids": [claim]}
    assert (await desk.run(TRANSACTIONS_MATCH_EXPENSE_PAYOUT, body, dry_run=True)).dry_run is True
    matched = await desk.answer(TRANSACTIONS_MATCH_EXPENSE_PAYOUT, body)
    assert (matched["transaction_id"], matched["total_sek"], matched["claim_count"]) == (body["transaction_id"], 500, 1)
    booked_on = await desk.session.execute(text("SELECT journal_entry_id FROM transactions WHERE id = :t"), {"t": body["transaction_id"]})
    assert str(booked_on.scalar_one()) == matched["journal_entry_id"]
    assert (await desk.run(TRANSACTIONS_MATCH_EXPENSE_PAYOUT, body)).code == "EXPENSE_PAYOUT_MATCH_TX_ALREADY_LINKED"
