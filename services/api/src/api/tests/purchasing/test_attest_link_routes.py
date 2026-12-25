"""Port of src/app/api/attest/__tests__/routes.test.ts (11): the attest mail's token door, /attest/{token}.

The TS mocked the attest service; here the link, the invoice, the policy and the members are rows and the real service
answers. The requests carry no login."""

from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping import documents_bucket as bucket_module
from api.bookkeeping.documents_bucket import LocalDocumentsBucket
from api.bookkeeping.storage_proxy import OPAQUE_DOCUMENT_CSP
from api.common.file_storage import LocalFileStorage
from api.common.token_rate_limit import create_token_rate_limiter
from api.models.user import User
from api.supplier_invoices import attest_link_route, attest_service
from api.supplier_invoices.attest_links import mint_attest_link
from api.tests.banking.conftest import insert_document
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.attest_fakes import AttestCompany, Told, fail_reads, make_attest_company, recorded_decisions
from api.tests.purchasing.conftest import set_role
from api.tests.purchasing.si_fakes import rows
from api.transactions.bank_feed_invites import hash_invite_token
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

pytestmark = pytest.mark.asyncio

UNKNOWN = "A" * 43


@pytest_asyncio.fixture
async def books(session: AsyncSession, company: UUID, user: User, other_user: User) -> AttestCompany:
  books = await make_attest_company(session, company, user, other_user)
  await session.execute(text("UPDATE companies SET name = 'Testbolaget AB' WHERE id = :c"), {"c": company})
  await books.policy([books.bo], mode="any")
  return books


@pytest.fixture(autouse=True)
def told(monkeypatch: pytest.MonkeyPatch) -> Any:
  monkeypatch.setattr(attest_link_route, "limiter", create_token_rate_limiter(max=30, window_ms=600_000))
  with recorded_decisions(monkeypatch) as decisions:
    yield decisions


async def mint(books: AttestCompany, invoice: str, attester: str | None = None) -> str:
  return (await mint_attest_link(books.session, books.id, invoice, attester or books.bo)).token


async def read(app: FastAPI, token: str) -> httpx.Response:
  return await anonymous(app, "GET", f"/attest/{token}")


async def decide(app: FastAPI, token: str, body: Any) -> httpx.Response:
  return await anonymous(app, "POST", f"/attest/{token}/decision", json=body)


async def consumed(books: AttestCompany, token: str) -> bool:
  found = await rows(books.session, "SELECT consumed_at FROM supplier_invoice_attest_links WHERE token_hash = :h", h=hash_invite_token(token))
  return found[0]["consumed_at"] is not None


async def trail(books: AttestCompany) -> list[tuple[str, str, str, str | None]]:
  found = await rows(books.session, "SELECT user_id, decision, source, comment FROM supplier_invoice_attestations WHERE company_id = :c", c=books.id)
  return [(str(r["user_id"]), r["decision"], r["source"], r["comment"]) for r in found]


async def test_answers_404_for_a_malformed_unknown_used_or_expired_token_and_for_an_attester_who_left(app: FastAPI, books: AttestCompany) -> None:
  invoice = await books.invoice()
  for token in ("not-a-token", UNKNOWN):
    res = await read(app, token)
    assert (res.status_code, res.json()["error"]["code"]) == (404, "NOT_FOUND")
  token = await mint(books, invoice)
  assert (await read(app, token)).status_code == 200
  await books.session.execute(text("UPDATE supplier_invoice_attest_links SET consumed_at = now()"))
  assert (await read(app, token)).status_code == 404
  await books.session.execute(text("UPDATE supplier_invoice_attest_links SET consumed_at = NULL, created_at = '1999-12-01', expires_at = '2000-01-01'"))
  assert (await decide(app, token, {"decision": "approve"})).status_code == 404

  left = await mint(books, invoice)
  await books.session.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": books.id, "u": books.bo})
  assert (await read(app, left)).status_code == 404
  assert (await decide(app, left, {"decision": "approve"})).status_code == 404
  assert await trail(books) == []


async def test_opens_for_a_viewer_the_policy_names_and_answers_404_to_an_invoicer(app: FastAPI, books: AttestCompany) -> None:
  await set_role(books.session, books.id, UUID(books.bo), "viewer")
  assert (await decide(app, await mint(books, await books.invoice()), {"decision": "approve"})).status_code == 200
  assert await trail(books) == [(books.bo, "approved", "email_link", None)]

  await set_role(books.session, books.id, UUID(books.bo), "invoicer")
  assert (await decide(app, await mint(books, await books.invoice()), {"decision": "approve"})).status_code == 404
  assert len(await trail(books)) == 1


async def test_an_archived_company_takes_no_decision(app: FastAPI, books: AttestCompany) -> None:
  token = await mint(books, await books.invoice())
  await books.session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": books.id})
  assert (await decide(app, token, {"decision": "approve"})).status_code == 404
  assert await trail(books) == []


async def test_the_token_is_stored_as_its_sha256_hash_never_in_clear(app: FastAPI, books: AttestCompany) -> None:
  token = await mint(books, await books.invoice())
  [row] = await rows(books.session, "SELECT to_jsonb(l)::text AS row, token_hash FROM supplier_invoice_attest_links l")
  assert token not in row["row"]
  assert row["token_hash"] == hash_invite_token(token)
  # A new link for the same attester and invoice replaces the open one.
  newer = await mint(books, (await rows(books.session, "SELECT supplier_invoice_id AS i FROM supplier_invoice_attest_links"))[0]["i"])
  assert (await read(app, token)).status_code == 404
  assert (await read(app, newer)).status_code == 200


async def test_shows_the_invoice_and_where_the_attest_stands(app: FastAPI, books: AttestCompany) -> None:
  document = await insert_document(books.session, books.id, UUID(books.anna))
  invoice = await books.invoice(supplier="Kontorsvaror AB", supplier_invoice_number="F-1", arrival_number=7, total=12500, document_id=document)
  token = await mint(books, invoice)
  res = await read(app, token)
  assert res.status_code == 200, res.text
  assert res.headers["cache-control"] == "private, no-store"
  data = res.json()["data"]
  assert data["invoice"] == {
    "supplier_name": "Kontorsvaror AB",
    "supplier_invoice_number": "F-1",
    "arrival_number": 7,
    "invoice_date": data["invoice"]["invoice_date"],
    "due_date": "2999-01-01",
    "total": 12500,
    "currency": "SEK",
    "has_document": True,
  }
  assert {key: value for key, value in data.items() if key not in ("invoice", "expires_at")} == {
    "company_name": "Testbolaget AB",
    "attester_name": "Bo",
    "registered_by": "Cilla",
    "state": "open",
    "may_approve": True,
    "may_reject": True,
    "reason": None,
    "approved_names": [],
    "remaining_names": ["Bo"],
    "mode": "any",
    "stage": None,
    "acts_for_name": None,
  }

  await attest_service.approve_supplier_invoice(books.ctx(books.bo), invoice, source="app")
  attested = (await read(app, token)).json()["data"]
  assert (attested["state"], attested["may_approve"], attested["reason"], attested["approved_names"]) == ("attested", False, "already_approved", ["Bo"])
  await books.session.execute(text("UPDATE supplier_invoices SET approved_at = NULL, approved_by = NULL, status = 'credited' WHERE id = :i"), {"i": invoice})
  assert (await read(app, token)).json()["data"]["state"] == "closed"


async def test_refuses_a_body_without_a_decision_with_400(app: FastAPI, books: AttestCompany) -> None:
  token = await mint(books, await books.invoice())
  for body, issues in (({"decision": "maybe"}, ["decision"]), ({}, ["decision"]), ({"decision": "approve", "comment": "x" * 1001}, ["comment"])):
    res = await decide(app, token, body)
    assert (res.status_code, res.json()["error"]["details"]) == (400, {"issues": issues})
  res = await anonymous(app, "POST", f"/attest/{token}/decision", content=b"{")
  assert (res.status_code, res.json()["error"]["details"]) == (400, {"reason": "invalid_json"})
  assert not await consumed(books, token)


async def test_approves_as_the_attester_from_email_link_and_consumes_the_link(app: FastAPI, books: AttestCompany, told: Told) -> None:
  await books.policy(mode="all")
  invoice = await books.invoice()
  first, second = await mint(books, invoice, books.anna), await mint(books, invoice)
  res = await decide(app, first, {"decision": "approve"})
  assert (res.status_code, res.json()["data"]) == (200, {"decision": "approved", "attested": False, "remaining_count": 1})
  assert await trail(books) == [(books.anna, "approved", "email_link", None)]
  assert await consumed(books, first)
  assert not await consumed(books, second)
  done = await decide(app, second, {"decision": "approve"})
  assert done.json()["data"] == {"decision": "approved", "attested": True, "remaining_count": 0}
  assert told == [(books.bo, invoice, "approved", None)]


async def test_keeps_the_link_when_the_attest_policy_refuses_the_decision(app: FastAPI, books: AttestCompany) -> None:
  await books.policy(mode="all")
  invoice = await books.invoice()
  await attest_service.approve_supplier_invoice(books.ctx(books.bo), invoice, source="app")
  token = await mint(books, invoice)
  res = await decide(app, token, {"decision": "approve"})
  assert (res.status_code, res.json()["error"]["code"]) == (409, "ATTEST_ALREADY_GIVEN")
  assert not await consumed(books, token)


async def test_rejects_with_the_comment(app: FastAPI, books: AttestCompany, told: Told) -> None:
  await books.policy(mode="all")
  invoice = await books.invoice()
  mine, other = await mint(books, invoice), await mint(books, invoice, books.anna)
  res = await decide(app, mine, {"decision": "reject", "comment": "Fel belopp"})
  assert (res.status_code, res.json()["data"]) == (200, {"decision": "rejected", "attested": False, "remaining_count": 0})
  assert await trail(books) == [(books.bo, "rejected", "email_link", "Fel belopp")]
  assert told == [(books.bo, invoice, "rejected", "Fel belopp")]
  assert (await read(app, mine)).status_code == 404
  assert (await read(app, other)).status_code == 404


async def test_serves_no_document_for_an_invoice_without_one(app: FastAPI, books: AttestCompany) -> None:
  token = await mint(books, await books.invoice())
  assert (await anonymous(app, "GET", f"/attest/{token}/document")).status_code == 404


async def test_serves_the_invoice_document_from_the_company_folder_and_nothing_from_a_key_outside_it(
  app: FastAPI, books: AttestCompany, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
  bucket = LocalDocumentsBucket(LocalFileStorage(tmp_path))
  monkeypatch.setattr(bucket_module, "documents_bucket", lambda: bucket)
  outside = f"documents/{uuid4()}/{uuid4()}/faktura.pdf"
  document = await insert_document(books.session, books.id, UUID(books.anna), file_name="faktura.pdf")
  [row] = await rows(books.session, "SELECT storage_path FROM document_attachments WHERE id = :d", d=document)
  for key in (row["storage_path"], outside):
    await bucket.upload(key, b"%PDF-1.7", "application/pdf")
  invoice = await books.invoice(document_id=document)
  token = await mint(books, invoice)
  url = f"/attest/{token}/document"
  res = await anonymous(app, "GET", url)
  assert (res.status_code, res.content) == (200, b"%PDF-1.7")
  assert (res.headers["content-type"], res.headers["cache-control"]) == ("application/pdf", "private, no-store")
  assert res.headers["x-content-type-options"] == "nosniff"
  assert res.headers["content-disposition"].startswith('inline; filename="faktura.pdf"')

  await books.session.execute(text("SET LOCAL session_replication_role = replica"))
  # Active content is served under the opaque policy; a stored type that says nothing falls back to the extension.
  for name, stored, shown, opaque in (
    ("sida.html", "text/html", "text/html", True),
    ("bild.PNG", "application/octet-stream", "image/png", False),
    ("fil.xyz", None, "application/octet-stream", True),
  ):
    await books.session.execute(text("UPDATE document_attachments SET file_name = :n, mime_type = :m WHERE id = :d"), {"n": name, "m": stored, "d": document})
    res = await anonymous(app, "GET", url)
    assert res.headers["content-type"].split(";")[0] == shown
    # The route's own policy; on the way out the proxy's page policy replaces it, as Accounted's did (csp.ts leaves the
    # attest documents out of DOCUMENT_ROUTE_RE; FOLLOWUPS).
    door: Any = SimpleNamespace(row={"company_id": str(books.id)}, session=books.session, op="t", log=get_logger("test"), request_id="t")
    own = await attest_link_route.attest_invoice_document_response(door, invoice)
    assert (own.headers.get("content-security-policy") == OPAQUE_DOCUMENT_CSP) is opaque

  await books.session.execute(text("UPDATE document_attachments SET storage_path = :p WHERE id = :d"), {"p": outside, "d": document})
  await books.session.execute(text("SET LOCAL session_replication_role = origin"))
  assert (await anonymous(app, "GET", url)).status_code == 404


async def test_holds_a_token_to_its_budget_and_answers_a_failed_read_with_500(app: FastAPI, books: AttestCompany, monkeypatch: pytest.MonkeyPatch) -> None:
  token = await mint(books, await books.invoice())
  for _ in range(30):
    assert attest_link_route.limiter.allow(token)
  res = await read(app, token)
  assert (res.status_code, res.json()["error"]["code"]) == (429, "RATE_LIMITED")
  fail_reads(monkeypatch, attest_link_route, "FROM supplier_invoices")
  assert (await read(app, await mint(books, await books.invoice()))).status_code == 500
