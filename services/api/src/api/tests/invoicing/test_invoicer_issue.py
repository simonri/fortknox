"""Port of src/app/api/invoices/[id]/__tests__/invoicer-issue.test.ts (6): finalize and mark-sent under the invoicing-only
role (crm#2280 follow-up), which issues documents and never touches the ledger or a payment.

The company-scoped session factory belongs to auth (still a stub): here it records its scope and hands the handler the
request's own session, so the routes run for real on what the role's scoped routes get. issue_and_book_invoice is
recorded, as in the TS.
"""

import inspect
import re
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.auth import company_scoped_client
from api.common import route_context
from api.events.bus import event_bus
from api.invoices import collection_endpoints, endpoints, mark_sent_endpoints
from api.invoices.issue_and_book import IssueResult
from api.models.user import User
from api.tests.invoicing.conftest import insert_invoice, invoice_row, set_role, upsert_settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ID = UUID("550e8400-e29b-41d4-a716-446655440000")


class Scoped:
  def __init__(self) -> None:
    self.scopes: list[dict[str, Any]] = []


@pytest.fixture
def scoped(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Scoped:
  recorder = Scoped()

  def create(scope: dict[str, Any], log: Any = None) -> AsyncSession:
    recorder.scopes.append(scope)
    return session

  monkeypatch.setattr(company_scoped_client, "create_company_scoped_session", create)
  return recorder


@pytest.fixture
def issued(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  calls: list[dict[str, Any]] = []

  async def issue(session: AsyncSession, **kwargs: Any) -> IssueResult:
    calls.append({"session": session, **kwargs})
    return IssueResult(ok=True)

  monkeypatch.setattr(mark_sent_endpoints, "issue_and_book_invoice", issue)
  return calls


@pytest_asyncio.fixture
async def invoicer(session: AsyncSession, company: UUID, user: User) -> None:
  await upsert_settings(session, company, user.id, invoice_prefix="2026", next_invoice_number=1)
  await insert_invoice(session, company, user.id, id=ID, document_type="invoice", status="draft", invoice_number=None)
  await set_role(session, company, user.id, "invoicer")


async def post(client: httpx.AsyncClient, path: str, body: Any = None) -> httpx.Response:
  return await client.post(f"/invoices/{ID}/{path}", **({} if body is None else {"json": body}))


@pytest.mark.usefixtures("invoicer")
class TestFinalizeUnderTheInvoicer:
  async def test_numbers_the_draft_and_announces_it_on_the_company_scoped_session(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scoped: Scoped, issued: list[Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    emitted: list[Any] = []

    async def emit(evt: Any, **kwargs: Any) -> None:
      emitted.append(evt)

    monkeypatch.setattr(event_bus, "emit", emit)
    # The scoped client is a service-role one in Accounted: the end-user write guard does not see it.
    await session.execute(text("ALTER TABLE invoices DISABLE TRIGGER aa_enforce_company_writer_role"))
    res = await post(client, "finalize")
    assert res.status_code == 200
    assert scoped.scopes == [{"company_id": str(company), "user_id": str(user.id)}]
    assert (await invoice_row(session, ID))["invoice_number"] == "2026001"
    # The one event is the one POST /invoices emits for a numbered invoice, and nothing was booked.
    assert [e.type for e in emitted] == ["invoice.created"]
    assert issued == []
    assert await session.scalar(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": company}) == 0

  async def test_has_no_way_to_the_ledger(self) -> None:
    source = inspect.getsource(inspect.unwrap(endpoints.finalize_invoice))
    assert not re.search(r"engine|invoice_entries|issue_and_book|credit_note_issue|create_journal_entry|commit_entry", source)
    # The same numbering step the already allowed POST /invoices runs.
    assert "ensure_invoice_number" in source
    assert "ensure_invoice_number" in inspect.getsource(collection_endpoints)

  async def test_refuses_an_invoice_that_is_not_an_unnumbered_draft(self, client: httpx.AsyncClient, session: AsyncSession, scoped: Scoped) -> None:
    await session.execute(text("UPDATE invoices SET status = 'sent', invoice_number = '2026009' WHERE id = :id"), {"id": ID})
    res = await post(client, "finalize")
    assert res.status_code >= 400
    assert (await invoice_row(session, ID))["invoice_number"] == "2026009"


@pytest.mark.usefixtures("invoicer")
class TestMarkSentUnderTheInvoicer:
  async def test_issues_the_draft_through_the_shared_issue_step_never_as_paid(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scoped: Scoped, issued: list[Any]
  ) -> None:
    res = await post(client, "mark-sent")
    assert res.status_code == 200
    assert res.json()["success"] is True
    assert res.json()["status"] == "sent"
    [call] = issued
    assert call["session"] is session
    assert (str(call["company_id"]), call["user_id"], call["paid_at_issue"]) == (str(company), user.id, None)
    assert len(scoped.scopes) == 1

  async def test_is_refused_paid_at_issue_which_would_also_register_the_payment(
    self, client: httpx.AsyncClient, session: AsyncSession, scoped: Scoped, issued: list[Any]
  ) -> None:
    res = await post(client, "mark-sent", {"paid_at_issue": {"account_number": "1930"}})
    assert res.status_code == 403
    assert res.json()["error"]["details"] == {"code": "INVOICER_PAID_AT_ISSUE_NOT_ALLOWED"}
    assert issued == []
    assert (await invoice_row(session, ID))["invoice_number"] is None

  async def test_leaves_paid_at_issue_for_the_roles_that_keep_the_books_and_an_unreported_role(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scoped: Scoped, issued: list[Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await session.execute(text("ALTER TABLE company_members DISABLE TRIGGER USER"))
    for role in ("owner", "admin", "member"):
      await set_role(session, company, user.id, role)
      issued.clear()
      res = await post(client, "mark-sent", {"paid_at_issue": {"account_number": "1930"}})
      assert (res.status_code, res.json()["status"]) == (200, "paid"), role
      assert issued[0]["paid_at_issue"] == "1930", role
    monkeypatch.setattr(mark_sent_endpoints, "is_invoicer_role", lambda role: route_context.invoicer_role.is_invoicer_role(None))
    res = await post(client, "mark-sent", {"paid_at_issue": {"account_number": "1930"}})
    assert res.status_code == 200
    assert scoped.scopes == []
