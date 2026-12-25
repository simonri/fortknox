"""Port of src/app/api/attest/__tests__/batch-routes.test.ts (14): the batched attest link's door, /attest/lista/{token}.

The TS mocked the attest service and the attestations table; here three invoices Alex (Cilla) registered wait on Kim (Bo),
the mail that listed them is a row, and the real service decides. The requests carry no login."""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.common.token_rate_limit import create_token_rate_limiter
from api.models.user import User
from api.supplier_invoices import attest_batch_route, attest_decision_notify
from api.supplier_invoices.attest_batches import AttestBatchIntent, store_attest_batches
from api.supplier_invoices.attest_service import approve_supplier_invoice, reject_supplier_invoice
from api.tests.banking.conftest import insert_document
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.attest_fakes import AttestCompany, make_attest_company
from api.tests.purchasing.conftest import set_role
from api.tests.purchasing.si_fakes import rows
from api.transactions.bank_feed_invites import hash_invite_token
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

UNKNOWN = "B" * 43
MAILED = "2026-10-31T12:00:00Z"
type Mails = list[tuple[str, list[tuple[str, str, str | None]]]]


@pytest.fixture(autouse=True)
def mails(monkeypatch: pytest.MonkeyPatch) -> Mails:
  """One entry per mail to a registrant: who decided, and what."""
  sent: Mails = []

  async def notify(_session: Any, _company_id: Any, attester: str, notices: Any) -> None:
    sent.append((attester, [(n.invoice_id, n.decision, n.comment) for n in notices]))

  monkeypatch.setattr(attest_decision_notify, "notify_attest_decisions_safely", notify)
  monkeypatch.setattr(attest_batch_route, "limiter", create_token_rate_limiter(max=120, window_ms=600_000))
  return sent


class Mail:
  """The batched mail to Bo: `token` opens it, `mf1`, `mf2` and `kb` are the invoices it lists."""

  def __init__(self, books: AttestCompany, token: str, invoices: list[str]) -> None:
    self.books, self.token = books, token
    self.mf1, self.mf2, self.kb = invoices

  async def read(self, app: FastAPI) -> httpx.Response:
    return await anonymous(app, "GET", f"/attest/lista/{self.token}")

  async def views(self, app: FastAPI) -> list[dict[str, Any]]:
    res = await self.read(app)
    assert res.status_code == 200, res.text
    return res.json()["data"]["invoices"]

  async def answer(self, app: FastAPI, decisions: Any) -> httpx.Response:
    return await anonymous(app, "POST", f"/attest/lista/{self.token}/decisions", json={"decisions": decisions})

  async def change(self, columns: str) -> None:
    await self.books.session.execute(text(f"UPDATE supplier_invoice_attest_batches SET {columns}"))

  async def is_consumed(self) -> bool:
    return (await rows(self.books.session, "SELECT consumed_at FROM supplier_invoice_attest_batches"))[0]["consumed_at"] is not None

  async def trail(self) -> list[tuple[str, str, str]]:
    found = await rows(
      self.books.session,
      "SELECT supplier_invoice_id, decision, source FROM supplier_invoice_attestations WHERE company_id = :c ORDER BY decided_at",
      c=self.books.id,
    )
    return [(str(r["supplier_invoice_id"]), r["decision"], r["source"]) for r in found]


@pytest_asyncio.fixture
async def mail(session: AsyncSession, company: UUID, user: User, other_user: User) -> Mail:
  books = await make_attest_company(session, company, user, other_user)
  await session.execute(text("UPDATE companies SET name = 'Kundbolaget AB' WHERE id = :c"), {"c": company})
  await books.policy([books.bo])
  document = await insert_document(session, company, user.id)
  mf1 = await books.invoice(supplier="Möbelfirman AB", total=29625, remaining_amount=29625, due_date="2020-09-15", status="overdue", document_id=document)
  mf2 = await books.invoice(supplier="Möbelfirman AB", total=29625, remaining_amount=29625)
  kb = await books.invoice(supplier="Konsultbolaget AB", total=11250, remaining_amount=11250)
  [stored] = await store_attest_batches(session, company, [AttestBatchIntent(attester_user_id=books.bo, kind="request", invoice_ids=(mf1, mf2, kb))])
  mail = Mail(books, stored.token, [mf1, mf2, kb])
  await mail.change(f"mail_sent_at = '{MAILED}', created_at = '{MAILED}'")
  return mail


async def test_answers_404_for_a_malformed_unknown_used_or_expired_token_and_for_an_attester_who_left(app: FastAPI, mail: Mail) -> None:
  for token in ("not-a-token", UNKNOWN):
    assert (await anonymous(app, "GET", f"/attest/lista/{token}")).status_code == 404
  approve = [{"invoice_id": mail.mf1, "decision": "approve"}]
  await mail.change("consumed_at = now()")
  assert (await mail.read(app)).status_code == 404
  await mail.change("consumed_at = NULL, created_at = '1999-12-01', expires_at = '2000-01-01'")
  assert (await mail.answer(app, approve)).status_code == 404
  await mail.change("expires_at = '2999-01-01'")
  assert (await mail.read(app)).status_code == 200
  await mail.books.session.execute(text("DELETE FROM company_members WHERE user_id = :u"), {"u": mail.books.bo})
  assert (await mail.read(app)).status_code == 404
  assert (await mail.answer(app, approve)).status_code == 404
  assert await mail.trail() == []


async def test_opens_for_a_viewer_the_policy_names_and_answers_404_to_an_invoicer(app: FastAPI, mail: Mail) -> None:
  books = mail.books
  await set_role(books.session, books.id, UUID(books.bo), "viewer")
  assert (await mail.read(app)).status_code == 200
  assert (await mail.answer(app, [{"invoice_id": mail.mf1, "decision": "approve"}])).status_code == 200
  assert await mail.trail() == [(mail.mf1, "approved", "email_link")]
  await set_role(books.session, books.id, UUID(books.bo), "invoicer")
  assert (await mail.read(app)).status_code == 404
  assert (await mail.answer(app, [{"invoice_id": mail.mf2, "decision": "approve"}])).status_code == 404
  assert len(await mail.trail()) == 1


async def test_an_archived_company_takes_no_decision(app: FastAPI, mail: Mail) -> None:
  await mail.books.session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": mail.books.id})
  assert (await mail.answer(app, [{"invoice_id": mail.mf1, "decision": "approve"}])).status_code == 404
  assert await mail.trail() == []


async def test_the_token_is_stored_as_its_sha256_hash_never_in_clear(mail: Mail) -> None:
  [row] = await rows(mail.books.session, "SELECT to_jsonb(b)::text AS row, token_hash FROM supplier_invoice_attest_batches b")
  assert mail.token not in row["row"]
  assert row["token_hash"] == hash_invite_token(mail.token)


async def test_shows_every_listed_invoice_in_the_mail_order(app: FastAPI, mail: Mail) -> None:
  res = await mail.read(app)
  assert (res.status_code, res.headers["cache-control"]) == (200, "private, no-store")
  data = res.json()["data"]
  assert (data["company_name"], data["attester_name"], data["kind"]) == ("Kundbolaget AB", "Bo", "request")
  assert [view["id"] for view in data["invoices"]] == [mail.mf1, mail.mf2, mail.kb]
  first, _, last = data["invoices"]
  assert {key: first[key] for key in ("state", "may_approve", "may_reject", "overdue", "registered_by", "has_document", "total", "reason", "stage")} == {
    "state": "open",
    "may_approve": True,
    "may_reject": True,
    "overdue": True,
    "registered_by": "Cilla",
    "has_document": True,
    "total": 29625,
    "reason": None,
    "stage": None,
  }
  assert (last["supplier_name"], last["overdue"], last["has_document"], last["acts_for_name"]) == ("Konsultbolaget AB", False, False, None)


async def test_closes_an_invoice_for_the_link_once_someone_rejected_it_after_the_mail_went_out(app: FastAPI, mail: Mail) -> None:
  books = mail.books
  await books.policy([books.anna, books.bo])
  assert (await reject_supplier_invoice(books.ctx(books.anna), mail.mf2, source="app")).ok
  view = (await mail.views(app))[1]
  assert (view["id"], view["state"], view["may_approve"], view["may_reject"]) == (mail.mf2, "closed", False, False)
  res = await mail.answer(app, [{"invoice_id": mail.mf2, "decision": "approve"}])
  assert res.json()["data"]["results"] == [{"invoice_id": mail.mf2, "ok": False, "code": "ATTEST_NOT_PENDING"}]
  assert len(await mail.trail()) == 1


async def test_counts_rejected_since_the_mail_from_when_the_mail_went_out(app: FastAPI, mail: Mail) -> None:
  books = mail.books
  await books.policy([books.anna, books.bo])
  assert (await reject_supplier_invoice(books.ctx(books.anna), mail.mf2, source="app")).ok
  # Stored before the rejection and tried again after it: the rejection came before this mail.
  await mail.change("mail_sent_at = clock_timestamp() + interval '1 minute'")
  assert (await mail.views(app))[1]["state"] == "open"
  res = await mail.answer(app, [{"invoice_id": mail.mf2, "decision": "approve"}])
  assert res.json()["data"]["results"] == [{"invoice_id": mail.mf2, "ok": True, "decision": "approved", "attested": True}]
  # Not handed to the provider yet: measured from when the link was stored.
  await mail.change(f"mail_sent_at = NULL, created_at = '{MAILED}'")
  assert (await reject_supplier_invoice(books.ctx(books.anna), mail.kb, source="app")).ok
  assert (await mail.views(app))[2]["state"] == "closed"


async def test_checks_again_right_before_each_decision(app: FastAPI, mail: Mail, monkeypatch: pytest.MonkeyPatch) -> None:
  books = mail.books
  await books.policy([books.anna, books.bo])

  async def approve_while_anna_rejects(ctx: Any, invoice_id: str, **kwargs: Any) -> Any:
    outcome = await approve_supplier_invoice(ctx, invoice_id, **kwargs)
    if invoice_id == mail.mf1:
      assert (await reject_supplier_invoice(books.ctx(books.anna), mail.mf2, source="app")).ok
    return outcome

  monkeypatch.setattr(attest_batch_route, "approve_supplier_invoice", approve_while_anna_rejects)
  res = await mail.answer(app, [{"invoice_id": i, "decision": "approve"} for i in (mail.mf1, mail.mf2, mail.kb)])
  assert res.json()["data"]["results"] == [
    {"invoice_id": mail.mf1, "ok": True, "decision": "approved", "attested": True},
    {"invoice_id": mail.mf2, "ok": False, "code": "ATTEST_NOT_PENDING"},
    {"invoice_id": mail.kb, "ok": True, "decision": "approved", "attested": True},
  ]


async def test_records_each_answer_reports_a_refusal_per_invoice_and_mails_the_registrant_once(app: FastAPI, mail: Mail, mails: Mails) -> None:
  books = mail.books
  await books.limit(books.bo, 20000)
  await books.session.execute(text("UPDATE supplier_invoices SET total = 10000 WHERE id = :i"), {"i": mail.mf1})
  elsewhere = str(uuid4())
  res = await mail.answer(
    app,
    [
      {"invoice_id": mail.mf1, "decision": "approve"},
      {"invoice_id": mail.mf2, "decision": "approve"},
      {"invoice_id": mail.kb, "decision": "reject", "comment": "  Fel belopp  "},
      {"invoice_id": elsewhere, "decision": "approve"},
      # Only the first answer for an invoice counts.
      {"invoice_id": mail.mf1, "decision": "reject"},
    ],
  )
  assert res.status_code == 200, res.text
  data = res.json()["data"]
  # Over the attester's limit the page offers Neka only; the service refuses the approval.
  assert data["results"] == [
    {"invoice_id": mail.mf1, "ok": True, "decision": "approved", "attested": True},
    {"invoice_id": mail.mf2, "ok": False, "code": "ATTEST_LIMIT_EXCEEDED"},
    {"invoice_id": mail.kb, "ok": True, "decision": "rejected"},
    {"invoice_id": elsewhere, "ok": False, "code": "NOT_FOUND"},
  ]
  assert [view["state"] for view in data["page"]["invoices"]] == ["attested", "open", "rejected"]
  assert await mail.trail() == [(mail.mf1, "approved", "email_link"), (mail.kb, "rejected", "email_link")]
  assert mails == [(books.bo, [(mail.mf1, "approved", None), (mail.kb, "rejected", "Fel belopp")])]
  # Something is still open (the refused one): the link keeps working.
  assert not await mail.is_consumed()


async def test_still_tells_the_registrant_when_a_decision_raises(app: FastAPI, mail: Mail, mails: Mails, monkeypatch: pytest.MonkeyPatch) -> None:
  async def approve(ctx: Any, invoice_id: str, **kwargs: Any) -> Any:
    if invoice_id == mail.mf2:
      raise RuntimeError("connection reset")
    return await approve_supplier_invoice(ctx, invoice_id, **kwargs)

  monkeypatch.setattr(attest_batch_route, "approve_supplier_invoice", approve)
  res = await mail.answer(app, [{"invoice_id": mail.mf1, "decision": "approve"}, {"invoice_id": mail.mf2, "decision": "approve"}])
  assert res.json()["data"]["results"] == [
    {"invoice_id": mail.mf1, "ok": True, "decision": "approved", "attested": True},
    {"invoice_id": mail.mf2, "ok": False, "code": "INTERNAL_ERROR"},
  ]
  assert mails == [(mail.books.bo, [(mail.mf1, "approved", None)])]


async def test_consumes_the_link_once_nothing_listed_is_left_to_decide(app: FastAPI, mail: Mail) -> None:
  # In all mode the attester's own approval leaves nothing for them to decide, whoever else is left.
  await mail.books.policy(mode="all")
  assert (await mail.answer(app, [{"invoice_id": i, "decision": "approve"} for i in (mail.mf1, mail.mf2)])).status_code == 200
  assert not await mail.is_consumed()
  res = await mail.answer(app, [{"invoice_id": mail.kb, "decision": "approve"}])
  assert [view["state"] for view in res.json()["data"]["page"]["invoices"]] == ["approved", "approved", "approved"]
  assert await mail.is_consumed()
  assert (await mail.read(app)).status_code == 404


async def test_answers_400_for_a_body_that_is_not_a_list_of_answers(app: FastAPI, mail: Mail) -> None:
  for decisions in (None, [], [{"invoice_id": "not-a-uuid", "decision": "approve"}], [{"invoice_id": mail.mf1, "decision": "maybe"}]):
    assert (await mail.answer(app, decisions)).status_code == 400
  too_many = [{"invoice_id": str(uuid4()), "decision": "approve"} for _ in range(101)]
  assert (await mail.answer(app, too_many)).status_code == 400
  assert await mail.trail() == []


async def test_serves_only_the_documents_of_the_invoices_the_link_lists(app: FastAPI, mail: Mail, monkeypatch: pytest.MonkeyPatch) -> None:
  from api.supplier_invoices import attest_link_endpoints
  from starlette.responses import PlainTextResponse

  served: list[str] = []

  async def document(_ctx: Any, invoice_id: str) -> Any:
    served.append(invoice_id)
    return PlainTextResponse("ok")

  monkeypatch.setattr(attest_link_endpoints, "attest_invoice_document_response", document)
  assert (await anonymous(app, "GET", f"/attest/lista/{mail.token}/document/{uuid4()}")).status_code == 404
  assert served == []
  assert (await anonymous(app, "GET", f"/attest/lista/{mail.token}/document/{mail.kb}")).status_code == 200
  assert served == [mail.kb]
