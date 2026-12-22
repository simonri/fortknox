"""Ports of the fiscal-period action route tests:

- src/app/api/bookkeeping/fiscal-periods/[id]/lock/__tests__/route.test.ts (5)
- src/app/api/bookkeeping/fiscal-periods/[id]/unlock/__tests__/route.test.ts (4)
- src/app/api/bookkeeping/fiscal-periods/[id]/close-external/__tests__/route.test.ts (5)
- src/app/api/bookkeeping/fiscal-periods/[id]/reopen-external/__tests__/route.test.ts (6)
- src/app/api/bookkeeping/fiscal-periods/[id]/entry-count/__tests__/route.test.ts (4)
- src/app/api/bookkeeping/fiscal-periods/[id]/opening-balance-review/__tests__/route.test.ts (8)
- src/app/api/bookkeeping/fiscal-periods/period-status/__tests__/route.test.ts (6)
- src/app/api/bookkeeping/fiscal-periods/[id]/reset/__tests__/route.test.ts (13)
- src/app/api/bookkeeping/fiscal-periods/[id]/year-end/__tests__/route.test.ts (10)

Where the TS mocked period-service, fiscal-year-reset or year-end-service, the same functions are replaced with
monkeypatch; the routes, the fiscal-year service between them and the error envelopes run for real. The TS's 403
(`requireWritePermission` mocked to refuse) is a viewer membership here. A few cases at the end run the ported period
service against the database too.
"""

import inspect
import re
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping import fiscal_year_reset, period_service, year_end_service
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.bookkeeping.sie_import_hold import assert_no_unfinished_sie_import
from api.closing import service as closing
from api.common.js_error import error_with
from api.common.refusal import coded_refusal
from api.common.user_facing import user_facing
from api.models.user import User
from api.sie import service as sie_service
from api.tests.bookkeeping.conftest import anonymous, insert_period, period_row
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, insert_posted_journal_entry
from api.tests.tenancy.conftest import make_company
from api.transactions import service as banking
from api.vat import service as vat
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/bookkeeping/fiscal-periods"


class Calls:
  def __init__(self) -> None:
    self.args: list[tuple[Any, ...]] = []


def replace(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, *, returns: Any = None, raises: BaseException | None = None) -> Calls:
  """vi.mocked(fn).mockResolvedValue / mockRejectedValue for an async service function."""
  calls = Calls()

  async def fake(*args: Any, **kwargs: Any) -> Any:
    calls.args.append(args)
    if raises is not None:
      raise raises
    return returns

  monkeypatch.setattr(module, name, fake)
  return calls


async def viewer_company(session: AsyncSession, user: User) -> UUID:
  return await make_company(session, user, role="viewer")


# ── POST /{id}/lock ──────────────────────────────────────────────────────────────────────────────────────────


class TestLock:
  async def test_locks_the_period_and_returns_it_on_success(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, period_service, "lock_period", returns={"id": "p1", "locked_at": "2026-06-15T00:00:00Z"})
    res = await client.post(f"{URL}/p1/lock")
    assert res.status_code == 200
    assert res.json()["data"]["id"] == "p1"

  async def test_maps_the_unbooked_transactions_error_to_a_400_not_a_500(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(
      monkeypatch,
      period_service,
      "lock_period",
      raises=user_facing(
        Exception("Kan inte låsa period: 3 affärstransaktion(er) saknar bokföring. Bokför alla transaktioner innan perioden låses."),
        "PERIOD_HAS_UNBOOKED_TRANSACTIONS",
      ),
    )
    res = await client.post(f"{URL}/p1/lock")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "PERIOD_HAS_UNBOOKED_TRANSACTIONS"

  async def test_maps_an_already_locked_period_to_a_409(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, period_service, "lock_period", raises=coded_refusal("PERIOD_LOCK_ALREADY_LOCKED", "Period is already locked"))
    res = await client.post(f"{URL}/p1/lock")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "PERIOD_LOCK_ALREADY_LOCKED"

  # crm#1029: a year an SIE import still holds. The refusal is written for the reader; the route must keep its sentence
  # and code instead of the 500 "Något gick fel" the database guard's English message used to become.
  async def test_answers_a_year_an_sie_import_holds_with_409_and_the_swedish_refusal(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    refusal: Exception | None = None
    try:
      assert_no_unfinished_sie_import({"name": "Räkenskapsår 2024", "import_hold": "imp-1"}, "lock")
    except Exception as e:
      refusal = e
    replace(monkeypatch, period_service, "lock_period", raises=refusal)
    res = await client.post(f"{URL}/p1/lock")
    assert res.status_code == 409
    body = res.json()
    assert body["error"]["code"] == "PERIOD_HAS_UNFINISHED_SIE_IMPORT"
    assert "Räkenskapsår 2024 kan inte låsas" in body["error"]["message"]
    assert "Ångra import" in body["error"]["message"]

  async def test_maps_a_missing_period_to_a_404(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, period_service, "lock_period", raises=coded_refusal("PERIOD_NOT_FOUND", "Fiscal period not found"))
    res = await client.post(f"{URL}/p1/lock")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "PERIOD_NOT_FOUND"


# ── POST /{id}/unlock ────────────────────────────────────────────────────────────────────────────────────────


class TestUnlock:
  async def test_unlocks_the_period_and_returns_it_on_success(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, period_service, "unlock_period", returns={"id": "p1", "locked_at": None})
    res = await client.post(f"{URL}/p1/unlock")
    assert res.status_code == 200
    assert res.json()["data"]["id"] == "p1"

  async def test_maps_a_not_locked_period_to_a_409(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, period_service, "unlock_period", raises=coded_refusal("PERIOD_UNLOCK_NOT_LOCKED", "Period is not locked"))
    res = await client.post(f"{URL}/p1/unlock")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "PERIOD_UNLOCK_NOT_LOCKED"

  async def test_maps_a_closed_period_to_a_409(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, period_service, "unlock_period", raises=coded_refusal("PERIOD_UNLOCK_CLOSED", "Cannot unlock a closed period"))
    res = await client.post(f"{URL}/p1/unlock")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "PERIOD_UNLOCK_CLOSED"

  async def test_maps_a_missing_period_to_a_404(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, period_service, "unlock_period", raises=coded_refusal("PERIOD_NOT_FOUND", "Fiscal period not found"))
    res = await client.post(f"{URL}/p1/unlock")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "PERIOD_NOT_FOUND"


# ── POST /{id}/close-external ────────────────────────────────────────────────────────────────────────────────


class TestCloseExternal:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", f"{URL}/period-1/close-external", json={})).status_code == 401

  async def test_returns_403_when_the_caller_lacks_write_permission(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await viewer_company(session, user)
    calls = replace(monkeypatch, period_service, "mark_period_closed_externally", returns={})
    res = await client.post(f"{URL}/period-1/close-external", json={})
    assert res.status_code == 403
    assert calls.args == []

  async def test_maps_a_service_refusal_to_its_registry_code(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(
      monkeypatch,
      period_service,
      "mark_period_closed_externally",
      raises=coded_refusal("FISCAL_PERIOD_CLOSE_EXTERNAL_ALREADY_CLOSED", "Period is already closed"),
    )
    res = await client.post(f"{URL}/period-1/close-external", json={})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "FISCAL_PERIOD_CLOSE_EXTERNAL_ALREADY_CLOSED"
    assert len(res.json()["error"]["message"]) > 0

  async def test_passes_the_swedish_unbooked_transactions_sentence_through(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(
      monkeypatch,
      period_service,
      "mark_period_closed_externally",
      raises=user_facing(
        Exception("Kan inte klarmarkera period: 2 banktransaktion(er) i perioden saknar bokföring (2 ej hanterade)."),
        "PERIOD_HAS_UNBOOKED_TRANSACTIONS",
      ),
    )
    res = await client.post(f"{URL}/period-1/close-external", json={})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "PERIOD_HAS_UNBOOKED_TRANSACTIONS"
    assert "2 banktransaktion(er)" in res.json()["error"]["message"]

  async def test_marks_the_period_on_the_happy_path(self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = replace(monkeypatch, period_service, "mark_period_closed_externally", returns={"id": "period-1", "is_closed": True, "closed_externally": True})
    res = await client.post(f"{URL}/period-1/close-external", json={})
    assert res.status_code == 200
    assert res.json()["data"]["is_closed"] is True
    assert res.json()["data"]["closed_externally"] is True
    assert calls.args[0][1:] == (company, user.id, "period-1")


# ── POST /{id}/reopen-external ───────────────────────────────────────────────────────────────────────────────


class TestReopenExternal:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = replace(monkeypatch, period_service, "reopen_externally_closed_period", returns={})
    assert (await anonymous(app, "POST", f"{URL}/p1/reopen-external")).status_code == 401
    assert calls.args == []

  async def test_returns_403_when_the_caller_lacks_write_permission(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await viewer_company(session, user)
    calls = replace(monkeypatch, period_service, "reopen_externally_closed_period", returns={})
    assert (await client.post(f"{URL}/p1/reopen-external")).status_code == 403
    assert calls.args == []

  async def test_reopens_the_period_and_returns_it_on_success(
    self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls = replace(
      monkeypatch, period_service, "reopen_externally_closed_period", returns={"id": "p1", "is_closed": False, "closed_externally": False, "locked_at": None}
    )
    res = await client.post(f"{URL}/p1/reopen-external")
    assert res.status_code == 200
    assert res.json()["data"]["id"] == "p1"
    assert res.json()["data"]["is_closed"] is False
    assert calls.args[0][1:] == (company, user.id, "p1")

  async def test_maps_a_missing_period_to_404(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, period_service, "reopen_externally_closed_period", raises=coded_refusal("PERIOD_NOT_FOUND", "Fiscal period not found"))
    res = await client.post(f"{URL}/p1/reopen-external")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "PERIOD_NOT_FOUND"

  async def test_maps_an_open_period_to_a_409(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, period_service, "reopen_externally_closed_period", raises=coded_refusal("PERIOD_REOPEN_NOT_CLOSED", "Period is not closed"))
    res = await client.post(f"{URL}/p1/reopen-external")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "PERIOD_REOPEN_NOT_CLOSED"

  async def test_maps_a_period_closed_by_a_year_end_run_to_a_409(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(
      monkeypatch,
      period_service,
      "reopen_externally_closed_period",
      raises=coded_refusal("PERIOD_REOPEN_NOT_EXTERNAL", "Period was closed with a year-end run in Accounted and cannot be reopened here"),
    )
    res = await client.post(f"{URL}/p1/reopen-external")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "PERIOD_REOPEN_NOT_EXTERNAL"


# ── GET /{id}/entry-count ────────────────────────────────────────────────────────────────────────────────────


class TestEntryCount:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", f"{URL}/period-1/entry-count")).status_code == 401

  async def test_returns_404_when_period_does_not_belong_to_company(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, other_user: User, company: UUID
  ) -> None:
    other_company = await make_company(session, other_user, active=False)
    foreign = await insert_period(session, other_company, other_user.id, "2026-01-01", "2026-12-31")
    res = await client.get(f"{URL}/{foreign}/entry-count")
    assert res.status_code == 404
    assert res.json() == {"error": "Räkenskapsår hittades inte"}

  async def test_returns_posted_count_on_happy_path(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    period = await insert_period(session, company, user.id, "2026-01-01", "2026-12-31")
    seeded = Seeded(user.id, company, period)
    for n in (1, 2, 3):
      await insert_posted_journal_entry(session, seeded, voucher_number=n)
    res = await client.get(f"{URL}/{period}/entry-count")
    assert res.status_code == 200
    assert res.json()["data"]["posted_count"] == 3

  async def test_returns_0_when_no_posted_entries_exist(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    period = await insert_period(session, company, user.id, "2026-01-01", "2026-12-31")
    res = await client.get(f"{URL}/{period}/entry-count")
    assert res.status_code == 200
    assert res.json()["data"]["posted_count"] == 0


# ── POST /{id}/opening-balance-review ────────────────────────────────────────────────────────────────────────

REVIEW_ID = "11111111-1111-4111-8111-111111111111"
REVIEW_TOKEN = "22222222-2222-4222-8222-222222222222"


ADMIN_MESSAGE_SV = "Endast ägare och administratörer kan bekräfta granskningen."


async def acknowledge_opening_balance_review(ctx: Any, input_: dict[str, Any], *, dry_run: bool) -> OperationOutcome:
  """The non-dry-run body of lib/import/opening-balance/review.ts acknowledgeOpeningBalanceReview, with its rpcRefusal:
  used only while sie_service's own is a PortStub (the route never asks for a dry run)."""
  assert not dry_run
  row = (
    (
      await ctx.session.execute(
        text(
          "SELECT id, name, opening_balance_entry_id, opening_balance_review_token FROM fiscal_periods " + "WHERE id = CAST(:id AS uuid) AND company_id = :c"
        ),
        {"id": input_["fiscal_period_id"], "c": ctx.company_id},
      )
    )
    .mappings()
    .one_or_none()
  )
  if row is None:
    return OperationOutcome(ok=False, code="OB_PERIOD_NOT_FOUND", details={"fiscal_period_id": input_["fiscal_period_id"]})
  period_id, entry_id = str(row["id"]), (str(row["opening_balance_entry_id"]) if row["opening_balance_entry_id"] else None)
  token = str(row["opening_balance_review_token"]) if row["opening_balance_review_token"] else None
  if not token:
    return OperationOutcome(ok=False, code="OB_REVIEW_NOT_PENDING", details={"fiscal_period_id": period_id, "period_name": row["name"]})
  token_moved = input_.get("review_token") is not None and input_["review_token"] != token
  entry_moved = input_.get("opening_balance_entry_id") is not None and input_["opening_balance_entry_id"] != entry_id
  if token_moved or entry_moved:
    return OperationOutcome(ok=False, code="OB_REVIEW_CHANGED", details={"fiscal_period_id": period_id, "period_name": row["name"]})
  try:
    await sie_service.acknowledge_sie_opening_balance_review(ctx.session, ctx.company_id, row["id"], ctx.user_id, token, entry_id)
  except Exception as err:
    sqlstate, message = getattr(err, "sqlstate", None), str(err)
    if sqlstate == "42501":
      return OperationOutcome(ok=False, code="FORBIDDEN", message_sv=ADMIN_MESSAGE_SV, details={"required_roles": ["owner", "admin"]})
    if sqlstate == "P0002":
      return OperationOutcome(ok=False, code="OB_PERIOD_NOT_FOUND", details={"fiscal_period_id": period_id})
    if sqlstate == "55000" and re.search(r"unfinished", message, re.I):
      return OperationOutcome(ok=False, code="OB_REVIEW_IMPORT_RUNNING", details={"fiscal_period_id": period_id})
    if sqlstate in ("55000", "40001", "55P03"):
      return OperationOutcome(ok=False, code="OB_REVIEW_CHANGED", details={"fiscal_period_id": period_id})
    raise
  return OperationOutcome(ok=True, data={"fiscal_period_id": period_id, "period_name": row["name"], "reviewed": True})


class Rpc:
  """supabase.rpc('acknowledge_sie_opening_balance_review'): records its arguments, answers the queued error."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.calls: list[tuple[Any, ...]] = []
    self.error: BaseException | None = None

    async def rpc(*args: Any) -> None:
      self.calls.append(args[1:])
      if self.error is not None:
        raise self.error

    monkeypatch.setattr(sie_service, "acknowledge_sie_opening_balance_review", rpc)
    if "raise PortStub(" in inspect.getsource(sie_service.acknowledge_opening_balance_review):
      monkeypatch.setattr(sie_service, "acknowledge_opening_balance_review", acknowledge_opening_balance_review)

  def refuse(self, sqlstate: str, message: str) -> None:
    self.error = error_with(message, sqlstate=sqlstate)


@pytest.fixture
def rpc(monkeypatch: pytest.MonkeyPatch) -> Rpc:
  return Rpc(monkeypatch)


async def open_review(session: AsyncSession, user: User, company: UUID, *, token: str | None = REVIEW_TOKEN, year: int = 2026) -> tuple[str, str]:
  """The year as review.ts reads it before the RPC: its IB verifikat and the review an SIE import left open."""
  period = await insert_period(session, company, user.id, f"{year}-01-01", f"{year}-12-31", name=f"Räkenskapsår {year}")
  entry = await insert_draft_journal_entry(session, Seeded(user.id, company, period), entry_date=date(year, 1, 1), source_type="opening_balance")
  import_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO sie_imports (id, user_id, company_id, filename, file_hash, sie_type, fiscal_period_id, status, transactions_count)
      VALUES (:id, :u, :c, 'test.se', :hash, 4, :fp, 'completed', 0)
    """),
    {"id": import_id, "u": user.id, "c": company, "hash": uuid4().hex, "fp": period},
  )
  await session.execute(
    text("""
      UPDATE fiscal_periods SET opening_balance_entry_id = :e, opening_balance_review_token = CAST(:t AS uuid),
        opening_balance_review_reason = CASE WHEN :t IS NULL THEN NULL ELSE 'import' END,
        opening_balance_review_import_id = CASE WHEN :t IS NULL THEN NULL ELSE CAST(:i AS uuid) END
      WHERE id = :p
    """),
    {"e": entry, "t": token, "i": str(import_id), "p": period},
  )
  return str(period), str(entry)


def review(client: httpx.AsyncClient, body: Any = None, period_id: str = REVIEW_ID, entry_id: str = REVIEW_ID) -> Any:
  return client.post(f"{URL}/{period_id}/opening-balance-review", json=body if body is not None else {"reviewToken": REVIEW_TOKEN, "expectedEntryId": entry_id})


class TestOpeningBalanceReview:
  """At the pin the route runs lib/import/opening-balance/review.ts (sie_service.acknowledge_opening_balance_review, a
  stub until import_export lands; its non-dry-run TS body above stands in while it is one). The year is a real row
  with its IB verifikat and open review; the RPC is replaced as the TS mocked supabase.rpc."""

  async def test_requires_authentication(self, app: FastAPI, rpc: Rpc) -> None:
    res = await anonymous(app, "POST", f"{URL}/{REVIEW_ID}/opening-balance-review", json={"reviewToken": REVIEW_TOKEN, "expectedEntryId": REVIEW_ID})
    assert res.status_code == 401
    assert rpc.calls == []

  async def test_refuses_viewers_before_invoking_the_rpc(self, client: httpx.AsyncClient, session: AsyncSession, user: User, rpc: Rpc) -> None:
    company = await viewer_company(session, user)
    period, entry = await open_review(session, user, company)
    assert (await review(client, period_id=period, entry_id=entry)).status_code == 403
    assert rpc.calls == []

  async def test_rejects_malformed_or_actor_forging_input(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, rpc: Rpc) -> None:
    period, entry = await open_review(session, user, company)
    assert (await review(client, {"reviewToken": "bad", "expectedEntryId": entry}, period_id=period)).status_code == 400
    assert (await review(client, {"reviewToken": REVIEW_TOKEN, "expectedEntryId": entry, "p_actor": "other"}, period_id=period)).status_code == 400
    assert (await review(client, period_id="bad")).status_code == 400
    assert rpc.calls == []

  async def test_answers_404_for_a_year_outside_the_company_before_the_rpc(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, rpc: Rpc
  ) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    period, entry = await open_review(session, user, other)
    res = await review(client, period_id=period, entry_id=entry)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "OB_PERIOD_NOT_FOUND"
    assert rpc.calls == []

  async def test_answers_409_when_the_year_has_no_open_review_or_another_one_than_the_dialog_showed(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, rpc: Rpc
  ) -> None:
    period, entry = await open_review(session, user, company, token=None)
    none = await review(client, period_id=period, entry_id=entry)
    assert none.status_code == 409
    assert none.json()["error"]["code"] == "OB_REVIEW_NOT_PENDING"
    period, entry = await open_review(session, user, company, token="44444444-4444-4444-8444-444444444444", year=2027)
    moved = await review(client, period_id=period, entry_id=entry)
    assert moved.status_code == 409
    assert moved.json()["error"]["code"] == "OB_REVIEW_CHANGED"
    assert rpc.calls == []

  @pytest.mark.parametrize(
    ("sqlstate", "message", "status", "error_code"),
    [
      ("42501", "", 403, "FORBIDDEN"),
      ("P0002", "", 404, "OB_PERIOD_NOT_FOUND"),
      ("40001", "", 409, "OB_REVIEW_CHANGED"),
      ("55000", "Opening balance review changed; reload before confirming", 409, "OB_REVIEW_CHANGED"),
      ("55000", "SIE import is unfinished: review after it completes", 409, "OB_REVIEW_IMPORT_RUNNING"),
      ("55P03", "", 409, "OB_REVIEW_CHANGED"),
    ],
  )
  async def test_maps_database_refusal_to_status_and_code(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, rpc: Rpc, sqlstate: str, message: str, status: int, error_code: str
  ) -> None:
    period, entry = await open_review(session, user, company)
    rpc.refuse(sqlstate, message or "Database refusal")
    res = await review(client, period_id=period, entry_id=entry)
    assert res.status_code == status
    assert res.json()["error"]["code"] == error_code

  async def test_answers_500_for_a_database_failure_that_is_not_a_refusal(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, rpc: Rpc
  ) -> None:
    period, entry = await open_review(session, user, company)
    rpc.refuse("XX000", "Database failure")
    assert (await review(client, period_id=period, entry_id=entry)).status_code == 500

  async def test_passes_the_authenticated_actor_and_exact_review_snapshot(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, rpc: Rpc
  ) -> None:
    period, entry = await open_review(session, user, company)
    res = await review(client, period_id=period, entry_id=entry)
    assert res.status_code == 200
    assert res.json() == {"data": {"reviewed": True}}
    assert rpc.calls == [(company, UUID(period), user.id, REVIEW_TOKEN, entry)]


# ── GET /period-status ───────────────────────────────────────────────────────────────────────────────────────


class TestPeriodStatus:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", f"{URL}/period-status", params={"date": "2026-01-15"})).status_code == 401

  async def test_returns_400_for_a_malformed_date(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = replace(monkeypatch, period_service, "resolve_period_status_for_date")
    res = await client.get(f"{URL}/period-status", params={"date": "15/01/2026"})
    assert res.status_code == 400
    assert calls.args == []

  async def test_returns_the_status_with_the_covering_period_name(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await insert_period(session, company, user.id, "2026-01-01", "2026-12-31", name="Räkenskapsår 2026")
    calls = replace(
      monkeypatch,
      period_service,
      "resolve_period_status_for_date",
      returns=period_service.PeriodStatusForDate(period_id=str(period), status="open", lock_date=None),
    )
    res = await client.get(f"{URL}/period-status", params={"date": "2026-01-15"})
    assert res.status_code == 200
    assert res.json()["data"]["status"] == "open"
    assert res.json()["data"]["period_name"] == "Räkenskapsår 2026"
    assert calls.args[0][1:] == (company, "2026-01-15")


Q3 = {"tax_period": "2026-Q3", "period_start": "2026-07-01", "period_end": "2026-09-30", "filed_on": "2026-11-11"}


class TestPeriodStatusFiledVat:
  """filed_vat: the filed momsperiod the date lies in (vat.filed_vat_periods_of_dates, a stub until vat lands)."""

  async def ask(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch, date: str) -> Any:
    period = await insert_period(session, company, user.id, "2026-01-01", "2026-12-31", name="Räkenskapsår 2026")
    replace(
      monkeypatch,
      period_service,
      "resolve_period_status_for_date",
      returns=period_service.PeriodStatusForDate(period_id=str(period), status="open", lock_date=None),
    )
    return await client.get(f"{URL}/period-status", params={"date": date})

  async def test_names_the_period_and_its_filing_date_for_an_open_date_in_a_filed_period(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    filed = replace(monkeypatch, vat, "filed_vat_periods_of_dates", returns={"2026-09-27": Q3})
    res = await self.ask(client, session, user, company, monkeypatch, "2026-09-27")
    assert res.status_code == 200
    assert res.json()["data"]["status"] == "open"
    assert res.json()["data"]["filed_vat"] == Q3
    assert filed.args[0][1:] == (company, ["2026-09-27"])

  async def test_is_null_for_a_date_in_no_filed_period(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, vat, "filed_vat_periods_of_dates", returns={})
    res = await self.ask(client, session, user, company, monkeypatch, "2026-10-20")
    assert res.json()["data"]["filed_vat"] is None

  async def test_answers_the_lock_verdict_with_filed_vat_null_when_the_filing_record_cannot_be_read(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, vat, "filed_vat_periods_of_dates", raises=Exception("deadlines unreadable"))
    res = await self.ask(client, session, user, company, monkeypatch, "2026-09-27")
    assert res.status_code == 200
    assert res.json()["data"]["status"] == "open"
    assert res.json()["data"]["filed_vat"] is None


# ── GET / POST /{id}/reset ───────────────────────────────────────────────────────────────────────────────────

# Route path ids are uuids: the route answers its 404 to anything else before it reads.
PERIOD_1 = "967b285e-2dcb-5661-91f6-68a799845858"

ELIGIBILITY = {
  "eligible": True,
  "blockers": [],
  "period": {"id": PERIOD_1, "name": "2026", "period_start": "2026-01-01", "period_end": "2026-12-31"},
  "counts": {"vouchers": 42, "documents_to_detach": 3},
}


class TestResetPreview:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = replace(monkeypatch, fiscal_year_reset, "get_fiscal_year_reset_eligibility")
    assert (await anonymous(app, "GET", f"{URL}/{PERIOD_1}/reset")).status_code == 401
    assert calls.args == []

  async def test_returns_the_eligibility_preview(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = replace(
      monkeypatch,
      fiscal_year_reset,
      "get_fiscal_year_reset_eligibility",
      returns=fiscal_year_reset.FiscalYearResetEligibilityOutcome(ok=True, eligibility=ELIGIBILITY),
    )
    res = await client.get(f"{URL}/{PERIOD_1}/reset")
    assert res.status_code == 200
    assert res.json()["data"] == ELIGIBILITY
    assert calls.args[0][1:] == (company, PERIOD_1)

  async def test_returns_404_when_the_period_does_not_exist(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(
      monkeypatch,
      fiscal_year_reset,
      "get_fiscal_year_reset_eligibility",
      returns=fiscal_year_reset.FiscalYearResetEligibilityOutcome(ok=False, code="FISCAL_YEAR_RESET_NOT_FOUND"),
    )
    res = await client.get(f"{URL}/{PERIOD_1}/reset")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "FISCAL_YEAR_RESET_NOT_FOUND"

  async def test_returns_403_when_the_caller_is_not_owner_admin(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(
      monkeypatch,
      fiscal_year_reset,
      "get_fiscal_year_reset_eligibility",
      returns=fiscal_year_reset.FiscalYearResetEligibilityOutcome(ok=False, code="FISCAL_YEAR_RESET_FORBIDDEN"),
    )
    res = await client.get(f"{URL}/{PERIOD_1}/reset")
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "FISCAL_YEAR_RESET_FORBIDDEN"

  async def test_maps_unexpected_codes_to_the_generic_500_envelope(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(
      monkeypatch,
      fiscal_year_reset,
      "get_fiscal_year_reset_eligibility",
      returns=fiscal_year_reset.FiscalYearResetEligibilityOutcome(ok=False, code="SOMETHING_ELSE"),
    )
    res = await client.get(f"{URL}/{PERIOD_1}/reset")
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "FISCAL_YEAR_RESET_FAILED"


def reset_post(client: httpx.AsyncClient, body: Any = None) -> Any:
  return client.post(f"{URL}/{PERIOD_1}/reset", json=body if body is not None else {"confirm_name": "2026"})


class TestResetExecute:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = replace(monkeypatch, fiscal_year_reset, "reset_fiscal_year")
    assert (await anonymous(app, "POST", f"{URL}/{PERIOD_1}/reset", json={"confirm_name": "2026"})).status_code == 401
    assert calls.args == []

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    await viewer_company(session, user)
    calls = replace(monkeypatch, fiscal_year_reset, "reset_fiscal_year")
    assert (await reset_post(client)).status_code == 403
    assert calls.args == []

  async def test_returns_400_when_confirm_name_is_missing(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = replace(monkeypatch, fiscal_year_reset, "reset_fiscal_year")
    assert (await reset_post(client, {})).status_code == 400
    assert calls.args == []

  async def test_executes_the_reset_and_returns_the_counts(self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = replace(
      monkeypatch,
      fiscal_year_reset,
      "reset_fiscal_year",
      returns=fiscal_year_reset.FiscalYearResetOutcome(ok=True, deleted=42, detached_documents=3, period_name="2026"),
    )
    res = await reset_post(client)
    assert res.status_code == 200
    assert res.json()["data"] == {"deleted": 42, "detachedDocuments": 3, "periodName": "2026"}
    assert calls.args[0][1:] == (company, PERIOD_1, user.id, "2026")

  async def test_returns_409_with_blockers_when_the_year_is_ineligible(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(
      monkeypatch,
      fiscal_year_reset,
      "reset_fiscal_year",
      returns=fiscal_year_reset.FiscalYearResetOutcome(ok=False, code="FISCAL_YEAR_RESET_INELIGIBLE", blockers=[{"code": "period_locked"}]),
    )
    res = await reset_post(client)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "FISCAL_YEAR_RESET_INELIGIBLE"
    assert res.json()["error"]["details"]["blockers"] == [{"code": "period_locked"}]

  async def test_returns_400_on_confirmation_mismatch(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(
      monkeypatch,
      fiscal_year_reset,
      "reset_fiscal_year",
      returns=fiscal_year_reset.FiscalYearResetOutcome(ok=False, code="FISCAL_YEAR_RESET_CONFIRMATION_MISMATCH"),
    )
    res = await reset_post(client, {"confirm_name": "fel namn"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "FISCAL_YEAR_RESET_CONFIRMATION_MISMATCH"

  async def test_returns_409_when_entries_are_linked_to_other_records(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(
      monkeypatch, fiscal_year_reset, "reset_fiscal_year", returns=fiscal_year_reset.FiscalYearResetOutcome(ok=False, code="FISCAL_YEAR_RESET_LINKED_ENTRIES")
    )
    res = await reset_post(client)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "FISCAL_YEAR_RESET_LINKED_ENTRIES"

  async def test_returns_404_when_the_period_does_not_exist(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, fiscal_year_reset, "reset_fiscal_year", returns=fiscal_year_reset.FiscalYearResetOutcome(ok=False, code="FISCAL_YEAR_RESET_NOT_FOUND"))
    res = await reset_post(client)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "FISCAL_YEAR_RESET_NOT_FOUND"


# ── POST /{id}/year-end ──────────────────────────────────────────────────────────────────────────────────────


class TestYearEndPreview:
  """The preview's "no tax booked" line is real state only (accounted#180): a profit year whose ledger, as it stands,
  computes to 0 kr bolagsskatt (underskottsavdrag) has nothing to book and gets no warning."""

  @pytest.fixture(autouse=True)
  def _preview(self, monkeypatch: pytest.MonkeyPatch) -> Calls:
    replace(monkeypatch, year_end_service, "validate_year_end_readiness", returns={"ready": True})
    return replace(monkeypatch, year_end_service, "preview_year_end_closing", returns={"netResult": 9_112.36, "bolagsskattMissing": True})

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", f"{URL}/{PERIOD_1}/year-end")).status_code == 401

  async def test_keeps_the_line_when_the_ledger_as_it_stands_carries_tax(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls = replace(monkeypatch, closing, "bolagsskatt_on_ledger", returns=1_976)
    res = await client.get(f"{URL}/{PERIOD_1}/year-end")
    assert res.status_code == 200
    assert res.json()["data"]["preview"]["bolagsskattMissing"] is True
    assert calls.args[0][1:] == (company, PERIOD_1)

  async def test_drops_the_line_when_the_tax_on_the_ledger_is_0_kr(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, closing, "bolagsskatt_on_ledger", returns=0)
    res = await client.get(f"{URL}/{PERIOD_1}/year-end")
    assert res.json()["data"]["preview"]["bolagsskattMissing"] is False

  async def test_keeps_the_advisory_line_when_the_tax_check_fails(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, closing, "bolagsskatt_on_ledger", raises=Exception("trial balance unavailable"))
    res = await client.get(f"{URL}/{PERIOD_1}/year-end")
    assert res.status_code == 200
    assert res.json()["data"]["preview"]["bolagsskattMissing"] is True

  async def test_does_not_compute_the_tax_when_the_preview_raises_no_tax_line(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, year_end_service, "preview_year_end_closing", returns={"netResult": -100, "bolagsskattMissing": False})
    calls = replace(monkeypatch, closing, "bolagsskatt_on_ledger", returns=0)
    await client.get(f"{URL}/{PERIOD_1}/year-end")
    assert calls.args == []

  async def test_returns_404_when_the_fiscal_period_is_missing(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, year_end_service, "preview_year_end_closing", raises=ValueError("Fiscal period not found"))
    res = await client.get(f"{URL}/{PERIOD_1}/year-end")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "PERIOD_NOT_FOUND"


class TestUuidPathIds:
  """Route path ids are uuids: the reset and year-end routes answer their 404 to anything else before they read."""

  async def test_a_path_id_that_is_not_a_uuid_is_the_routes_own_404(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = replace(monkeypatch, fiscal_year_reset, "get_fiscal_year_reset_eligibility")
    for method, path, code in [
      ("GET", "reset", "FISCAL_YEAR_RESET_NOT_FOUND"),
      ("POST", "reset", "FISCAL_YEAR_RESET_NOT_FOUND"),
      ("GET", "year-end", "PERIOD_NOT_FOUND"),
      ("POST", "year-end", "PERIOD_NOT_FOUND"),
    ]:
      res = await client.request(method, f"{URL}/period-1/{path}", json={"confirm_name": "2026"} if method == "POST" else None)
      assert res.status_code == 404, (method, path)
      assert res.json()["error"]["code"] == code
    assert calls.args == []


class TestYearEnd:
  @pytest.fixture(autouse=True)
  def _executed(self, monkeypatch: pytest.MonkeyPatch) -> Calls:
    return replace(monkeypatch, year_end_service, "execute_year_end_closing", returns={"closingEntry": {"id": "closing-1"}, "nextPeriod": {"id": "period-2"}})

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", f"{URL}/{PERIOD_1}/year-end")).status_code == 401

  async def test_returns_a_specific_409_for_a_period_without_posted_result_activity(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, year_end_service, "execute_year_end_closing", raises=ValueError("No result accounts to close: period has no activity"))
    res = await client.post(f"{URL}/{PERIOD_1}/year-end")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "YEAR_END_NO_ACTIVITY"

  async def test_returns_404_when_the_fiscal_period_is_missing(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, year_end_service, "execute_year_end_closing", raises=ValueError("Fiscal period not found"))
    res = await client.post(f"{URL}/{PERIOD_1}/year-end")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "PERIOD_NOT_FOUND"

  async def test_returns_the_completed_year_end_result(self, client: httpx.AsyncClient, user: User, company: UUID, _executed: Calls) -> None:
    res = await client.post(f"{URL}/{PERIOD_1}/year-end")
    assert res.status_code == 200
    assert res.json()["data"]["closingEntry"]["id"] == "closing-1"
    *args, posting = _executed.args[0][1:]
    assert args == [company, user.id, PERIOD_1]
    assert posting()["linkBasis"] == {"link_basis": "user_created", "link_evidence": None}


# ── The ported period service behind the routes, against the database (no TS counterpart in this chunk) ────


def no_unbooked(monkeypatch: pytest.MonkeyPatch, untriaged: int = 0, business_unbooked: int = 0) -> None:
  replace(
    monkeypatch,
    banking,
    "count_unbooked_bank_transactions",
    returns={"total": untriaged + business_unbooked, "untriaged": untriaged, "business_unbooked": business_unbooked},
  )


class TestPeriodServiceThroughTheRoutes:
  async def test_lock_then_unlock_writes_the_audit_row(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    no_unbooked(monkeypatch)
    period = await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", name="FY 2025")
    locked = await client.post(f"{URL}/{period}/lock")
    assert locked.status_code == 200
    assert locked.json()["data"]["locked_at"] is not None
    unlocked = await client.post(f"{URL}/{period}/unlock")
    assert unlocked.status_code == 200
    assert unlocked.json()["data"]["locked_at"] is None
    description = (
      await session.execute(
        text("SELECT description FROM audit_log WHERE record_id = :r AND description LIKE 'Period unlocked:%'"),
        {"r": period},
      )
    ).scalar_one()
    assert description == "Period unlocked: FY 2025 (2025-01-01 to 2025-12-31)"

  async def test_lock_answers_the_service_refusals_with_their_codes(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    no_unbooked(monkeypatch)
    period = await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", name="FY 2025")
    assert (await client.post(f"{URL}/{period}/lock")).status_code == 200
    again = await client.post(f"{URL}/{period}/lock")
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "PERIOD_LOCK_ALREADY_LOCKED"
    missing = await client.post(f"{URL}/{uuid4()}/lock")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "PERIOD_NOT_FOUND"
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :p"), {"p": period})
    closed = await client.post(f"{URL}/{period}/lock")
    assert closed.status_code == 409
    assert closed.json()["error"]["code"] == "PERIOD_ALREADY_CLOSED"

  async def test_lock_refuses_while_bank_transactions_owe_a_verifikation(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    no_unbooked(monkeypatch, untriaged=2, business_unbooked=1)
    period = await insert_period(session, company, user.id, "2025-01-01", "2025-12-31")
    res = await client.post(f"{URL}/{period}/lock")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "PERIOD_HAS_UNBOOKED_TRANSACTIONS"
    assert (await period_row(session, period))["locked_at"] is None

  async def test_klarmarkera_refuses_a_natively_bookkept_year_with_result_lines(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    no_unbooked(monkeypatch)
    period = await insert_period(session, company, user.id, "2025-01-01", "2025-12-31")
    await insert_posted_journal_entry(session, Seeded(user.id, company, period), voucher_number=1, entry_date=date(2025, 6, 1))
    res = await client.post(f"{URL}/{period}/close-external")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "FISCAL_PERIOD_CLOSE_EXTERNAL_NATIVE_BOOKKEEPING"
    assert "resultatkonton (3000-8999)" in res.json()["error"]["message"]

  async def test_klarmarkera_and_its_undo_on_an_empty_year(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    no_unbooked(monkeypatch)
    period = await insert_period(session, company, user.id, "2024-01-01", "2024-12-31")
    closed = await client.post(f"{URL}/{period}/close-external")
    assert closed.status_code == 200
    assert closed.json()["data"]["is_closed"] is True
    assert closed.json()["data"]["closed_externally"] is True
    assert closed.json()["data"]["locked_at"] is not None
    reopened = await client.post(f"{URL}/{period}/reopen-external")
    assert reopened.status_code == 200
    assert reopened.json()["data"]["is_closed"] is False
    assert reopened.json()["data"]["locked_at"] is None

  async def test_klarmarkera_keeps_the_lock_time_of_an_already_locked_year(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    no_unbooked(monkeypatch)
    period = await insert_period(session, company, user.id, "2024-01-01", "2024-12-31", locked=True)
    locked_at = (await period_row(session, period))["locked_at"]
    closed = await client.post(f"{URL}/{period}/close-external")
    assert closed.status_code == 200
    row = await period_row(session, period)
    assert (row["is_closed"], row["closed_externally"], row["locked_at"]) == (True, True, locked_at)
    reopened = await client.post(f"{URL}/{period}/reopen-external")
    assert reopened.status_code == 200
    assert (await period_row(session, period))["locked_at"] is None

  async def test_period_status_reads_the_company_lock_date(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", name="FY 2025")
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through) VALUES (:c, :u, DATE '2025-06-30')"), {"c": company, "u": user.id}
    )
    res = await client.get(f"{URL}/period-status", params={"date": "2025-03-01"})
    assert res.json()["data"] == {
      "status": "locked",
      "period_id": res.json()["data"]["period_id"],
      "lock_date": "2025-06-30",
      "period_name": "FY 2025",
      "filed_vat": None,
    }
    res = await client.get(f"{URL}/period-status", params={"date": "2025-09-01"})
    assert res.json()["data"]["status"] == "open"
    res = await client.get(f"{URL}/period-status", params={"date": "2030-01-01"})
    assert res.json()["data"] == {"status": "open", "period_id": None, "lock_date": None, "period_name": None, "filed_vat": None}

  async def test_entry_count_for_an_unknown_id_is_404(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get(f"{URL}/{uuid4()}/entry-count")).status_code == 404
    assert (await client.get(f"{URL}/not-a-uuid/entry-count")).status_code == 404

  async def test_a_period_update_that_finds_no_row_fails_with_the_postgrest_message(self, session: AsyncSession, user: User, company: UUID) -> None:
    # The TS's `Failed to <op> period: ${updateError?.message}` after .single() on 0 rows (PGRST116).
    period = await insert_period(session, company, user.id, "2024-01-01", "2024-12-31")
    with pytest.raises(period_service.PeriodServiceError) as raised:
      await period_service._update_period(session, company, str(period), {"locked_at": None}, " AND is_closed = true", failure="Failed to unlock period")
    assert str(raised.value) == "Failed to unlock period: JSON object requested, multiple (or no) rows returned"

  async def test_a_refused_period_update_carries_the_postgres_message_and_keeps_the_transaction(self, session: AsyncSession, user: User, company: UUID) -> None:
    period = await insert_period(session, company, user.id, "2024-01-01", "2024-12-31")
    with pytest.raises(period_service.PeriodServiceError) as raised:
      await period_service._update_period(session, company, str(period), {"name": None}, failure="Failed to lock period")
    message = str(raised.value)
    assert message.startswith("Failed to lock period: ")
    assert "null value in column" in message
    # Postgres' own message, not the SQL statement SQLAlchemy wraps around it.
    assert "UPDATE fiscal_periods" not in message
    assert (await period_row(session, period))["name"] == "FY 2024"
