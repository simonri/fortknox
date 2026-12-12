"""Port of src/app/api/bookkeeping/journal-entries/__tests__/route.no-document-required.test.ts (10, bookkeeping.delta.04):
"Inget underlag krävs" chosen in the voucher form at creation. POST /bookkeeping/journal-entries posts the verifikat,
then marks it through the same function as POST /journal-entries/{id}/no-document-required (api.bookkeeping.
no_doc_required, tested there), and answers the mark beside the entry. The engine and the mark are replaced, as the TS
mocked createJournalEntry / createDraftEntry and setNoDocumentRequired.
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.bookkeeping import engine, no_doc_required
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.models.user import User
from api.tests.bookkeeping.conftest import anonymous
from api.tests.bookkeeping.journal_fixtures import Calls, replace
from api.tests.fixtures.accounted_rows import make_journal_entry
from fastapi import FastAPI
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

URL = "/bookkeeping/journal-entries"
VALID_UUID = "11111111-1111-4111-8111-111111111111"
NOT_MARKED = "posted verifikat could not be marked no-document-required"

# A bank fee: the kind of verifikat that has no external underlag.
BANK_FEE: dict[str, Any] = {
  "fiscal_period_id": VALID_UUID,
  "entry_date": "2026-11-02",
  "description": "Bankavgift november",
  "lines": [
    {"account_number": "6570", "debit_amount": 95, "credit_amount": 0},
    {"account_number": "1930", "debit_amount": 0, "credit_amount": 95},
  ],
}


class Order:
  """The order the engine and the mark were called in (vi's invocationCallOrder)."""

  def __init__(self) -> None:
    self.calls: list[str] = []


def _engine(monkeypatch: pytest.MonkeyPatch, order: Order, name: str, *, returns: Any = None, raises: BaseException | None = None) -> Calls:
  calls = Calls()

  async def fake(*args: Any, **kwargs: Any) -> Any:
    order.calls.append(name)
    calls.args.append(args)
    calls.kwargs.append(kwargs)
    if raises is not None:
      raise raises
    return returns

  monkeypatch.setattr(engine, name, fake)
  return calls


def _mark(monkeypatch: pytest.MonkeyPatch, order: Order, *, returns: OperationOutcome | None = None, raises: BaseException | None = None) -> Calls:
  calls = Calls()

  async def fake(*args: Any, **kwargs: Any) -> OperationOutcome:
    order.calls.append("set_no_document_required")
    calls.args.append(args)
    calls.kwargs.append(kwargs)
    if raises is not None:
      raise raises
    return returns or OperationOutcome(ok=True, data={"journal_entry_id": "je-1", "exempted": True, "reason": None})

  monkeypatch.setattr(no_doc_required, "set_no_document_required", fake)
  return calls


@pytest.fixture
def order() -> Order:
  return Order()


@pytest.fixture
def mark(monkeypatch: pytest.MonkeyPatch, order: Order) -> Calls:
  return _mark(monkeypatch, order)


@pytest.fixture(autouse=True)
def _bank_matcher(monkeypatch: pytest.MonkeyPatch, company: UUID) -> None:
  # The posted verifikat's meeting with its bank row (route.bank-link.test.ts) is not this test's.
  from api.reconciliation import voucher_bank_link

  replace(monkeypatch, voucher_bank_link, "link_open_bank_rows_to_voucher", returns={"linked": 0, "suggested": 0})


class TestNoDocumentRequiredAtCreation:
  async def test_returns_401_when_not_authenticated_and_marks_nothing(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch, order: Order, mark: Calls) -> None:
    create = _engine(monkeypatch, order, "create_journal_entry")
    res = await anonymous(app, "POST", URL, json={**BANK_FEE, "no_document_required": {"reason": "Bankavgift"}})
    assert res.status_code == 401, res.text
    assert create.args == []
    assert mark.args == []

  async def test_refuses_a_reason_over_200_characters_with_400_before_anything_is_posted(
    self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, order: Order, mark: Calls
  ) -> None:
    create = _engine(monkeypatch, order, "create_journal_entry")
    res = await client.post(URL, json={**BANK_FEE, "no_document_required": {"reason": "x" * 201}})
    assert res.status_code == 400, res.text
    assert [e["field"] for e in res.json()["errors"]] == ["no_document_required.reason"]
    assert create.args == []
    assert mark.args == []

  async def test_refuses_an_unknown_key_in_the_choice_with_400(
    self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, order: Order, mark: Calls
  ) -> None:
    create = _engine(monkeypatch, order, "create_journal_entry")
    res = await client.post(URL, json={**BANK_FEE, "no_document_required": {"reason": None, "user_id": "someone-else"}})
    assert res.status_code == 400, res.text
    assert create.args == []

  async def test_posts_the_verifikat_then_marks_it_with_the_reason_through_the_shared_rule(
    self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch, order: Order, mark: Calls
  ) -> None:
    entry = make_journal_entry(id="je-1", voucher_series="A", voucher_number=7)
    create = _engine(monkeypatch, order, "create_journal_entry", returns=entry)
    res = await client.post(URL, json={**BANK_FEE, "no_document_required": {"reason": "  Bankavgift  "}})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["data"] == entry
    assert body["no_document_required"] is True
    # The engine never sees the choice.
    assert len(create.args) == 1
    assert "no_document_required" not in create.args[0][3]
    assert len(mark.args) == 1
    ctx, entry_id, reason = mark.args[0]
    assert (str(ctx.company_id), str(ctx.user_id)) == (str(company), str(user.id))
    assert (entry_id, reason) == ("je-1", "Bankavgift")
    # Marked after the posting, never before.
    assert order.calls == ["create_journal_entry", "set_no_document_required"]

  async def test_stores_no_reason_for_an_empty_or_missing_one(
    self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, order: Order, mark: Calls
  ) -> None:
    _engine(monkeypatch, order, "create_journal_entry", returns=make_journal_entry(id="je-1"))
    await client.post(URL, json={**BANK_FEE, "no_document_required": {"reason": "   "}})
    await client.post(URL, json={**BANK_FEE, "no_document_required": {}})
    assert [args[1:] for args in mark.args] == [("je-1", None), ("je-1", None)]

  async def test_marks_nothing_and_answers_as_before_when_the_choice_is_not_sent(
    self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, order: Order, mark: Calls
  ) -> None:
    _engine(monkeypatch, order, "create_journal_entry", returns=make_journal_entry(id="je-1"))
    res = await client.post(URL, json=BANK_FEE)
    assert res.status_code == 200, res.text
    assert "no_document_required" not in res.json()
    assert mark.args == []

  async def test_marks_nothing_on_a_draft_only_a_posting_is_marked(
    self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, order: Order, mark: Calls
  ) -> None:
    draft = _engine(monkeypatch, order, "create_draft_entry", returns=make_journal_entry(id="draft-1", status="draft"))
    res = await client.post(URL, params={"as_draft": "true"}, json={**BANK_FEE, "no_document_required": {"reason": "Bankavgift"}})
    assert res.status_code == 200, res.text
    assert "no_document_required" not in res.json()
    assert len(draft.args) == 1
    assert "no_document_required" not in draft.args[0][3]
    assert mark.args == []

  async def test_answers_the_posted_verifikat_with_no_document_required_false_when_the_mark_is_refused_and_logs_it(
    self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, order: Order
  ) -> None:
    entry = make_journal_entry(id="je-1")
    _engine(monkeypatch, order, "create_journal_entry", returns=entry)
    _mark(monkeypatch, order, returns=OperationOutcome(ok=False, code="NO_DOC_REQUIRED_FAILED"))
    with capture_logs() as logs:
      res = await client.post(URL, json={**BANK_FEE, "no_document_required": {"reason": "Bankavgift"}})
    assert res.status_code == 200, res.text
    assert res.json()["data"] == entry
    assert res.json()["no_document_required"] is False
    [logged] = [log for log in logs if log["event"] == NOT_MARKED]
    assert logged["log_level"] == "error"
    assert "error" not in logged
    assert (logged["journal_entry_id"], logged["code"]) == ("je-1", "NO_DOC_REQUIRED_FAILED")

  async def test_still_answers_the_posted_verifikat_when_the_mark_raises(
    self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, order: Order
  ) -> None:
    entry = make_journal_entry(id="je-1")
    _engine(monkeypatch, order, "create_journal_entry", returns=entry)
    _mark(monkeypatch, order, raises=RuntimeError("connection reset"))
    with capture_logs() as logs:
      res = await client.post(URL, json={**BANK_FEE, "no_document_required": {"reason": None}})
    assert res.status_code == 200, res.text
    assert res.json()["data"] == entry
    assert res.json()["no_document_required"] is False
    [logged] = [log for log in logs if log["event"] == NOT_MARKED]
    assert "connection reset" in logged["error"]
    assert logged["journal_entry_id"] == "je-1"

  async def test_marks_nothing_when_the_posting_fails(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, order: Order, mark: Calls) -> None:
    _engine(monkeypatch, order, "create_journal_entry", raises=RuntimeError("Unbalanced entry"))
    res = await client.post(URL, json={**BANK_FEE, "no_document_required": {"reason": "Bankavgift"}})
    assert res.status_code == 400, res.text
    assert mark.args == []
