"""Port of src/app/api/supplier-invoices/[id]/approve/__tests__/route.test.ts (6): POST /supplier-invoices/{id}/approve.

The TS door mocked the attest service; here the invoice, the policy and the members are rows and the real service
answers. The cases of route.overdue.test.ts (#1206), which the TS moved to the service's suite when the door stopped
writing itself, follow with the row asserted.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext
from api.events.bus import event_bus
from api.models.user import User
from api.supplier_invoices import attest_service
from api.tests.banking.conftest import insert_transaction
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.conftest import set_role
from api.tests.purchasing.si_fakes import add_attest_policy, add_member, insert_si, put, rows
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PAST = "2000-01-01"
FUTURE = "2999-01-01"


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  emitted: list[Any] = []

  async def emit(evt: Any, *_args: Any, **_kwargs: Any) -> None:
    emitted.append(evt)

  monkeypatch.setattr(event_bus, "emit", emit)
  return emitted


def url(invoice_id: str) -> str:
  return f"/supplier-invoices/{invoice_id}/approve"


async def stored(session: AsyncSession, invoice_id: str) -> dict[str, Any]:
  return (await rows(session, "SELECT status, approved_at, approved_by FROM supplier_invoices WHERE id = :id", id=invoice_id))[0]


async def test_returns_401_when_not_authenticated(app: FastAPI) -> None:
  res = await anonymous(app, "POST", url(str(uuid4())))
  assert res.status_code == 401


async def test_returns_404_for_an_invoice_of_no_company_of_the_caller(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.post(url(str(uuid4())))
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "SI_NOT_FOUND"


async def test_returns_400_for_an_invoice_already_attested(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  invoice = await insert_si(session, company, user.id, status="approved", approved_at="2026-01-01T08:00:00Z")
  res = await client.post(url(invoice))
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_APPROVE_NOT_REGISTERED"


async def test_returns_403_attest_not_allowed_and_409_attest_already_given_from_the_attest_policy(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, other_user: User
) -> None:
  await add_member(session, company, other_user)
  await add_attest_policy(session, company, [user, other_user], mode="all")
  registered_by_me = await insert_si(session, company, user.id, due_date=FUTURE)
  refused = await client.post(url(registered_by_me))
  assert refused.status_code == 403
  assert refused.json()["error"]["code"] == "ATTEST_NOT_ALLOWED"

  invoice = await insert_si(session, company, other_user.id, due_date=FUTURE, supplier_invoice_number="LF-002")
  await session.execute(text("UPDATE company_attest_policies SET preparer_may_attest = true"))
  assert (await client.post(url(invoice))).status_code == 200
  again = await client.post(url(invoice))
  assert again.status_code == 409
  assert again.json()["error"]["code"] == "ATTEST_ALREADY_GIVEN"


async def test_returns_403_attest_limit_exceeded_when_the_limit_cannot_count_toward_the_invoice(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, other_user: User
) -> None:
  await add_member(session, company, other_user)
  await add_attest_policy(session, company, [user])
  await put(session, "company_attest_limits", {"company_id": company, "user_id": user.id, "max_amount_sek": 5000})
  invoice = await insert_si(session, company, other_user.id, due_date=FUTURE)
  res = await client.post(url(invoice))
  assert res.status_code == 403
  error = res.json()["error"]
  assert error["code"] == "ATTEST_LIMIT_EXCEEDED"
  assert "attestgräns" in error["message"].lower()
  assert error["details"] == {"reason": "limit", "limit_sek": 5000, "amount_sek": 12500}
  assert await rows(session, "SELECT 1 FROM supplier_invoice_attestations") == []


async def test_attests_as_the_signed_in_user_from_the_app_and_answers_where_the_attest_stands(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, other_user: User, events: list[Any]
) -> None:
  await add_member(session, company, other_user)
  await add_attest_policy(session, company, [user, other_user], mode="all", preparer_may_attest=True)
  invoice = await insert_si(session, company, other_user.id, due_date=FUTURE)
  res = await client.post(url(invoice))
  assert res.status_code == 200
  data = res.json()["data"]
  assert data["id"] == invoice
  assert data["status"] == "registered"
  assert data["attest"]["approved"] is False
  assert data["attest"]["remaining"] == [str(other_user.id)]
  trail = await rows(session, "SELECT user_id, decision, source, amount_sek FROM supplier_invoice_attestations WHERE supplier_invoice_id = :i", i=invoice)
  assert [(str(row["user_id"]), row["decision"], row["source"], row["amount_sek"]) for row in trail] == [(str(user.id), "approved", "app", 12500)]
  assert events == []


async def test_lets_a_viewer_attest_only_what_the_policy_asks_of_them(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, other_user: User
) -> None:
  """The route has no requireWrite (crm#1569); the service holds a viewer to the policy."""
  await add_member(session, company, other_user)
  await set_role(session, company, user.id, "viewer")
  ungoverned = await insert_si(session, company, other_user.id, due_date=FUTURE)
  res = await client.post(url(ungoverned))
  assert res.status_code == 403
  assert res.json()["error"]["code"] == "FORBIDDEN"
  assert (await stored(session, ungoverned))["approved_at"] is None

  await add_attest_policy(session, company, [user])
  res = await client.post(url(ungoverned))
  assert res.status_code == 200, res.text
  assert str((await stored(session, ungoverned))["approved_by"]) == str(user.id)


@pytest.mark.parametrize("role", ["member", "viewer"])
async def test_the_bank_payment_is_suggested_whoever_attests(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, other_user: User, role: str
) -> None:
  """The handler of supplier_invoice.approved writes as the service role in the TS."""
  await add_member(session, company, other_user)
  await add_attest_policy(session, company, [user])
  invoice = await insert_si(session, company, other_user.id, due_date=FUTURE)
  await session.execute(text("UPDATE supplier_invoices SET invoice_date = '2026-06-05' WHERE id = :i"), {"i": invoice})
  bank_row = await insert_transaction(session, company, user.id, date=date(2026, 6, 8), amount=-12500)
  await set_role(session, company, user.id, role)
  assert (await client.post(url(invoice))).status_code == 200
  found = await rows(session, "SELECT potential_supplier_invoice_id FROM transactions WHERE id = :t", t=bank_row)
  assert [str(row["potential_supplier_invoice_id"]) for row in found] == [invoice]


@pytest.mark.parametrize(("role", "policy"), [("member", False), ("member", True), ("viewer", True)])
async def test_the_audit_log_names_the_attester_not_the_registrant(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, other_user: User, role: str, policy: bool
) -> None:
  """attest-service.ts: "the actor header keeps the audit log on the signed-in user"."""
  await add_member(session, company, other_user)
  await set_role(session, company, user.id, role)
  if policy:
    await add_attest_policy(session, company, [user])
  invoice = await insert_si(session, company, other_user.id, due_date=FUTURE)
  assert (await client.post(url(invoice))).status_code == 200
  audited = await rows(
    session,
    "SELECT user_id, actor_id, actor_type FROM audit_log WHERE table_name = 'supplier_invoices' AND record_id = :i AND action = 'UPDATE'",
    i=invoice,
  )
  assert audited == [{"user_id": user.id, "actor_id": user.id, "actor_type": "user"}]


async def test_a_user_with_no_membership_attests_nothing_and_one_whose_role_cannot_attest_is_refused(
  session: AsyncSession, company: UUID, user: User, other_user: User
) -> None:
  invoice = await insert_si(session, company, user.id, due_date=FUTURE)
  ctx = OperationContext(session=session, company_id=company, user_id=other_user.id, log=structlog.get_logger("test"))
  outsider = await attest_service.approve_supplier_invoice(ctx, invoice, source="app")
  assert (outsider.ok, outsider.code) == (False, "SI_NOT_FOUND")
  dry = await attest_service.approve_supplier_invoice(ctx, invoice, source="app", dry_run=True)
  assert (dry.ok, dry.code, dry.details) == (False, "FORBIDDEN", {"reason": "not_member"})

  await add_member(session, company, other_user, "invoicer")
  invoicer = await attest_service.approve_supplier_invoice(ctx, invoice, source="app")
  assert (invoicer.ok, invoicer.code, invoicer.details) == (False, "FORBIDDEN", {"reason": "not_member"})
  assert (await stored(session, invoice))["approved_at"] is None


# ── route.overdue.test.ts (#1206) and the door's former cases, against the service ──────────────────────────────────


async def test_approves_a_registered_invoice_and_emits_supplier_invoice_approved(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, events: list[Any]
) -> None:
  invoice = await insert_si(session, company, user.id, status="registered", due_date=FUTURE)
  res = await client.post(url(invoice))
  assert res.status_code == 200
  data = res.json()["data"]
  assert (data["id"], data["status"]) == (invoice, "approved")
  assert data["approved_at"]
  assert data["attest"]["approved"] is True
  assert [e.type for e in events] == ["supplier_invoice.approved"]
  assert events[0].payload.user_id == str(user.id)


async def test_approves_an_overdue_invoice_and_keeps_the_overdue_label_while_late(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  invoice = await insert_si(session, company, user.id, status="overdue", due_date=PAST, remaining_amount=1000)
  assert (await client.post(url(invoice))).status_code == 200
  row = await stored(session, invoice)
  assert row["status"] == "overdue"
  assert row["approved_at"] is not None


async def test_lands_on_approved_when_the_invoice_is_no_longer_past_due(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  invoice = await insert_si(session, company, user.id, status="overdue", due_date=FUTURE, remaining_amount=1000)
  assert (await client.post(url(invoice))).status_code == 200
  assert (await stored(session, invoice))["status"] == "approved"


async def test_refuses_when_another_approval_lands_before_the_lock(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, events: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
  invoice = await insert_si(session, company, user.id, status="registered", due_date=FUTURE)
  real = attest_service.attest_supplier_invoice

  async def raced(*args: Any) -> Any:
    await session.execute(text("UPDATE supplier_invoices SET status = 'approved', approved_at = now() WHERE id = :id"), {"id": invoice})
    return await real(*args)

  monkeypatch.setattr(attest_service, "attest_supplier_invoice", raced)
  res = await client.post(url(invoice))
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_APPROVE_NOT_REGISTERED"
  assert res.json()["error"]["details"] == {"current_status": "approved", "reason": "race"}
  assert events == []


async def test_refuses_a_second_approval_of_an_already_attested_overdue_invoice(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  invoice = await insert_si(session, company, user.id, status="overdue", due_date=PAST, remaining_amount=1000, approved_at="2026-01-01T08:00:00Z")
  res = await client.post(url(invoice))
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_APPROVE_NOT_REGISTERED"
