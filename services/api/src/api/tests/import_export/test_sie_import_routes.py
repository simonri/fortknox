"""The SIE import's routes (ports of the route tests under src/app/api/import/sie/: [id], [id]/recovery, [id]/replace,
[id]/undo, create-accounts, execute/jobs-routes and the list's own).

The imports, years and verifikat are real rows. Submission, the undo and resume RPCs and the file decoder are stubs of
later chunks, so a test names the answer they give; the refusals go through the real job_database_error."""

import json
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping.journal_rpc import RpcError
from api.common.user_facing import user_facing
from api.models.user import User
from api.settings import settings
from api.sie import import_endpoints, import_jobs, service
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, insert_fiscal_period, insert_posted_journal_entry, seed_company
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.parties.conftest import anonymous, as_viewer
from api.worker._enqueue import JobQueueManager
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LIST, UPLOAD = "/import/sie", "/import/sie/upload"
EXECUTE, CREATE, HOLDS = "/import/sie/execute", "/import/sie/create-accounts", "/import/sie/holds"
HEADER = "#SIETYP 4\n#RAR 0 20260101 20261231"
MISSING = "11111111-1111-4111-8111-111111111111"


@pytest.fixture(autouse=True)
def queue(job_queue_manager: JobQueueManager) -> JobQueueManager:
  return job_queue_manager


def _queued(queue: JobQueueManager) -> list[tuple[str, tuple[Any, ...]]]:
  return [(name, args) for name, args, _, _ in queue._enqueued_jobs]


@pytest_asyncio.fixture
async def year(session: AsyncSession, company: UUID, user: User) -> UUID:
  return await insert_fiscal_period(session, user.id, company, period_start=date(2026, 1, 1), period_end=date(2026, 12, 31), name="2026")


async def _import(session: AsyncSession, company: UUID, user: User, **values: Any) -> str:
  row = {"company_id": company, "user_id": user.id, "filename": "bok.se", "file_hash": uuid4().hex, "sie_type": 4, "status": "failed", **values}
  if row.get("job_state"):
    row = {"job_kind": "import", "job_phase": "vouchers", **row}
  statement = f"INSERT INTO sie_imports ({', '.join(row)}) VALUES ({', '.join(f':{c}' for c in row)}) RETURNING id"
  return str((await session.execute(text(statement), row)).scalar_one())


async def _time_out(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, table: str) -> None:
  """Every read of `table` fails with a statement timeout (Accounted's queued 57014)."""
  await session.execute(text(f"ALTER TABLE {table} RENAME TO {table}_hidden"))
  await session.execute(
    text(
      "CREATE FUNCTION pg_temp.time_out() RETURNS boolean LANGUAGE plpgsql AS "
      + "$$ BEGIN RAISE EXCEPTION 'canceling statement due to statement timeout' USING ERRCODE = '57014'; END $$"
    )
  )
  await session.execute(text(f"CREATE VIEW {table} AS SELECT * FROM {table}_hidden WHERE pg_temp.time_out()"))


def _code(response: httpx.Response) -> tuple[int, str]:
  return response.status_code, response.json()["error"]["code"]


@pytest.mark.parametrize("path", ["", "/recovery"])
async def test_keeps_the_hosted_mfa_refusal(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
  from api.auth import require_auth

  async def not_assured(info: Any) -> bool:
    return False

  monkeypatch.setattr(require_auth, "mfa_step_up_applies", lambda info: True)
  monkeypatch.setattr(require_auth, "session_is_mfa_assured", not_assured)
  response = await client.get(f"/import/sie/{MISSING}{path}")
  assert (response.status_code, response.json()) == (403, {"error": "MFA verification required"})


class TestImportById:
  @pytest.mark.parametrize("method", ["GET", "DELETE"])
  async def test_answers_401_when_unauthenticated(self, app: FastAPI, company: UUID, method: str) -> None:
    assert (await anonymous(app, method, f"/import/sie/{MISSING}")).status_code == 401

  async def test_refuses_a_viewers_delete(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await as_viewer(session, company, user)
    assert (await client.delete(f"/import/sie/{MISSING}")).status_code == 403

  @pytest.mark.parametrize("status", ["completed", "failed"])
  async def test_keeps_a_legacy_import_with_bilingual_guidance(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, status: str
  ) -> None:
    import_id = await _import(session, company, user, status=status)
    response = await client.delete(f"/import/sie/{import_id}")
    assert _code(response) == (409, "SIE_IMPORT_LEGACY_REVIEW_REQUIRED")
    error = response.json()["error"]
    assert "Importhistoriken bevaras" in error["message"]
    assert "Granska" in error["message"]
    assert "Review" in error["message_en"]
    assert error["remediation"]["tool"] == "gnubok_sie_import_status"
    assert (await session.execute(text("SELECT count(*) FROM sie_imports WHERE id = :i"), {"i": import_id})).scalar_one() == 1

  async def test_keeps_a_tracked_job(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    import_id = await _import(session, company, user, status="completed", job_state="completed")
    assert _code(await client.delete(f"/import/sie/{import_id}")) == (403, "SIE_IMPORT_HISTORY_RETAINED")

  async def test_the_history_reads_the_first_of_a_repeated_parameter(self, client: httpx.AsyncClient, company: UUID) -> None:
    body = (await client.get(f"{LIST}?limit=10&limit=5&offset=0&offset=3")).json()
    assert (body["limit"], body["offset"]) == (10, 0)

  async def test_returns_a_legacy_import_with_its_review_link(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    import_id = await _import(session, company, user)
    response = await client.get(f"/import/sie/{import_id}")
    assert response.status_code == 200
    body = response.json()
    assert (body["data"]["id"], body["data"]["filename"]) == (import_id, "bok.se")
    assert body["recovery_url"] == f"/api/import/sie/{import_id}/recovery"
    assert response.headers["cache-control"] == "private, no-store"

  async def test_answers_a_progress_poll_without_a_review_link(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    import_id = await _import(session, company, user, status="completed", job_state="completed", chunks_total=3, chunks_done=3)
    body = (await client.get(f"/import/sie/{import_id}?progress")).json()
    assert "recovery_url" not in body
    assert (body["data"]["job_state"], body["data"]["chunks_done"]) == ("completed", 3)
    assert "filename" not in body["data"]

  @pytest.mark.parametrize("method", ["GET", "DELETE"])
  async def test_refuses_a_malformed_id_and_does_not_find_another_companys(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, method: str
  ) -> None:
    foreign = await _import(session, await _other_company(session), user)
    assert _code(await client.request(method, "/import/sie/invalid")) == (400, "VALIDATION_ERROR")
    assert _code(await client.request(method, f"/import/sie/{MISSING}")) == (404, "NOT_FOUND")
    assert _code(await client.request(method, f"/import/sie/{foreign}")) == (404, "NOT_FOUND")

  @pytest.mark.parametrize("method", ["GET", "DELETE"])
  async def test_does_not_disguise_a_timeout_as_a_missing_import(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, method: str
  ) -> None:
    import_id = await _import(session, company, user)
    await _time_out(monkeypatch, session, "sie_imports")
    assert (await client.request(method, f"/import/sie/{import_id}")).status_code == 503


async def _other_company(session: AsyncSession) -> UUID:
  return (await seed_company(session)).company_id


class TestRecovery:
  async def test_answers_401_when_unauthenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", f"/import/sie/{MISSING}/recovery")).status_code == 401

  async def test_refuses_a_malformed_id_and_does_not_find_another_companys(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    foreign = await _import(session, await _other_company(session), user)
    assert _code(await client.get("/import/sie/not-a-uuid/recovery")) == (400, "VALIDATION_ERROR")
    for import_id in (MISSING, foreign):
      assert _code(await client.get(f"/import/sie/{import_id}/recovery")) == (404, "NOT_FOUND")

  async def test_reviews_an_import_without_year_metadata(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    import_id = await _import(session, company, user)
    response = await client.get(f"/import/sie/{import_id}/recovery")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    data = response.json()["data"]
    assert (data["importId"], data["periodResolution"], data["period"], data["entries"]) == (import_id, "missing", None, None)
    assert data["hasArchiveReference"] is False

  async def test_finds_the_year_and_refuses_contradictory_metadata(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, year: UUID
  ) -> None:
    dates = {"fiscal_year_start": date(2026, 1, 1), "fiscal_year_end": date(2026, 12, 31)}

    async def review(**values: Any) -> dict[str, Any]:
      return (await client.get(f"/import/sie/{await _import(session, company, user, **values)}/recovery")).json()["data"]

    linked = await review(fiscal_period_id=year, **dates)
    assert (linked["periodResolution"], linked["period"]["id"]) == ("linked", str(year))
    assert linked["entries"] == {"all": 0, "posted": 0, "importOrOpening": 0}
    assert (await review(**dates))["periodResolution"] == "exact_dates"
    contradicted = await review(fiscal_period_id=year, fiscal_year_start=date(2025, 1, 1))
    assert (contradicted["periodResolution"], contradicted["period"]) == ("conflicting", None)

  async def test_answers_409_for_a_tracked_job(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    import_id = await _import(session, company, user, status="completed", job_state="completed")
    assert _code(await client.get(f"/import/sie/{import_id}/recovery")) == (409, "CONFLICT")

  async def test_answers_503_on_a_timeout(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    import_id = await _import(session, company, user)
    await _time_out(monkeypatch, session, "sie_imports")
    response = await client.get(f"/import/sie/{import_id}/recovery")
    assert response.status_code == 503
    assert "data" not in response.json()


LOCKED = "Bokföringen är låst t.o.m. 2025-12-31. Lås upp till och med 2024-03-04 först under Inställningar > Bokföring och försök igen."
DOORS = {
  "undo": ("POST", "action", {"action": "undo"}),
  "resume": ("POST", "action", {"action": "resume"}),
  "compatibility-undo": ("DELETE", "undo", None),
  "compatibility-replace": ("POST", "replace", None),
}


class JobRpcs:
  """The undo and resume RPCs: what they were called with, and the row or refusal they answer."""

  def __init__(self) -> None:
    self.calls: list[tuple[Any, ...]] = []
    self.refusal: RpcError | None = None

  def answer(self, name: str, state: str) -> Any:
    async def rpc(session: AsyncSession, company_id: UUID, import_id: str, actor: UUID, *stamp: Any) -> dict[str, Any]:
      self.calls.append((name, company_id, str(import_id), actor, *stamp))
      if self.refusal is not None:
        raise self.refusal
      return {"id": UUID(import_id), "job_state": state}

    return rpc


@pytest.fixture
def rpcs(monkeypatch: pytest.MonkeyPatch) -> JobRpcs:
  fake = JobRpcs()
  monkeypatch.setattr(service, "request_sie_import_undo", fake.answer("undo", "undoing"))
  monkeypatch.setattr(service, "resume_sie_import_job", fake.answer("resume", "running"))
  return fake


async def _act(client: httpx.AsyncClient, door: str, import_id: str) -> httpx.Response:
  method, path, body = DOORS[door]
  return await client.request(method, f"/import/sie/{import_id}/{path}", json=body)


class TestActions:
  @pytest.mark.parametrize("door", DOORS)
  async def test_requires_a_signed_in_writer(
    self, app: FastAPI, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rpcs: JobRpcs, door: str
  ) -> None:
    import_id = await _import(session, company, user, status="pending", job_state="paused")
    method, path, body = DOORS[door]
    assert (await anonymous(app, method, f"/import/sie/{import_id}/{path}", json=body)).status_code == 401
    await as_viewer(session, company, user)
    assert (await _act(client, door, import_id)).status_code == 403
    assert rpcs.calls == []

  @pytest.mark.parametrize("door", DOORS)
  async def test_does_not_find_a_missing_or_foreign_import(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rpcs: JobRpcs, door: str
  ) -> None:
    foreign = await _import(session, await _other_company(session), user, status="pending", job_state="paused")
    for import_id in (MISSING, foreign):
      assert _code(await _act(client, door, import_id)) == (404, "NOT_FOUND")
    assert rpcs.calls == []

  @pytest.mark.parametrize("door", DOORS)
  async def test_guides_a_legacy_import_to_its_review(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rpcs: JobRpcs, queue: JobQueueManager, door: str
  ) -> None:
    response = await _act(client, door, await _import(session, company, user))
    assert _code(response) == (409, "SIE_IMPORT_LEGACY_REVIEW_REQUIRED")
    assert "Review" in response.json()["error"]["message_en"]
    assert response.json()["error"]["remediation"]["tool"] == "gnubok_sie_import_status"
    assert (rpcs.calls, _queued(queue)) == ([], [])

  @pytest.mark.parametrize("door", DOORS)
  async def test_answers_a_locked_range_with_the_databases_sentence(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rpcs: JobRpcs, queue: JobQueueManager, door: str
  ) -> None:
    import_id = await _import(session, company, user, status="pending", job_state="paused")
    rpcs.refusal = RpcError(f"SIE_IMPORT_PERIOD_LOCKED: {LOCKED}", "55000")
    response = await _act(client, door, import_id)
    assert _code(response) == (409, "SIE_IMPORT_PERIOD_LOCKED")
    assert response.json()["error"]["message"] == LOCKED
    assert _queued(queue) == []

  @pytest.mark.parametrize("door", ["undo", "resume"])
  async def test_queues_the_worker_as_the_signed_in_user(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rpcs: JobRpcs, queue: JobQueueManager, door: str
  ) -> None:
    import_id = await _import(session, company, user, status="pending", job_state="paused")
    response = await _act(client, door, import_id)
    assert (response.status_code, response.headers["retry-after"]) == (202, "2")
    assert response.json()["data"]["id"] == import_id
    # An undo records who asked for it, for its stornos.
    stamp = ("user", "SIE undo") if door == "undo" else ()
    assert rpcs.calls == [(door, company, import_id, user.id, *stamp)]
    assert _queued(queue) == [("sie.run_import", (import_id,))]

  @pytest.mark.parametrize("door", ["compatibility-undo", "compatibility-replace"])
  async def test_queues_the_undo_without_claiming_it_is_done(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, rpcs: JobRpcs, queue: JobQueueManager, door: str
  ) -> None:
    import_id = await _import(session, company, user, status="completed", job_state="completed")
    response = await _act(client, door, import_id)
    assert response.status_code == 202
    assert (response.json()["importId"], response.json()["state"]) == (import_id, "undoing")
    assert [call[:4] for call in rpcs.calls] == [("undo", company, import_id, user.id)]
    assert _queued(queue) == [("sie.run_import", (import_id,))]

  async def test_refuses_an_unknown_action(self, client: httpx.AsyncClient, company: UUID, rpcs: JobRpcs) -> None:
    assert (await client.post(f"/import/sie/{MISSING}/action", json={"action": "delete"})).status_code == 400
    assert rpcs.calls == []

  async def test_names_the_corrections_that_stop_an_undo(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, year: UUID, rpcs: JobRpcs
  ) -> None:
    import_id = await _import(session, company, user, status="completed", job_state="completed")
    rpcs.refusal = RpcError("SIE undo requires review: an imported voucher has a live correction", "55000")
    static = await _act(client, "undo", import_id)
    assert _code(static) == (409, "SIE_IMPORT_HAS_LIVE_CORRECTION")

    async def draft(correction_of: UUID | None, batch: str | None) -> UUID:
      created = await session.execute(
        text(
          "INSERT INTO journal_entries (user_id, company_id, fiscal_period_id, voucher_number, entry_date, description, source_type, status, "
          + "correction_of_id, import_batch_id, source_ordinal, source_content_hash) "
          + "VALUES (:u, :c, :p, 0, '2026-02-01', 'x', :s, 'draft', :of, :batch, :ordinal, :hash) RETURNING id"
        ),
        {
          "u": user.id,
          "c": company,
          "p": year,
          "s": "import" if batch else "manual",
          "of": correction_of,
          "batch": batch,
          "ordinal": 0 if batch else None,
          "hash": "0" * 64 if batch else None,
        },
      )
      return created.scalar_one()

    original = await draft(None, import_id)
    # Two steps down, to be found from the bottom up.
    await draft(await draft(original, None), None)
    named = (await _act(client, "undo", import_id)).json()["error"]
    assert named["code"] == "SIE_IMPORT_HAS_LIVE_CORRECTION"
    assert named["message"] != static.json()["error"]["message"]
    assert "ett verifikat med en rättelse som är ett utkast, ett verifikat med en rättelse som är ett utkast" in named["message"]
    assert named["message"].startswith("Importen kan inte ångras: ")


class TestJobDatabaseError:
  async def test_keeps_the_meaning_of_each_refusal(self) -> None:
    def code(message: str, pg_code: str | None) -> str | None:
      return import_jobs.job_database_error(message, pg_code).code

    assert code("Legacy SIE import requires reviewed reconciliation before replacement", "55000") == "SIE_IMPORT_LEGACY_REVIEW_REQUIRED"
    assert code("SIE import is unfinished: resume or undo it first", "55000") == "SIE_IMPORT_UNFINISHED"
    assert code("SIE retry has different mapping or options", "23505") == "SIE_IMPORT_PERIOD_ALREADY_IMPORTED"
    # A sentence only speaks under its own SQLSTATE.
    assert code("SIE import is unfinished: resume or undo it first", "22023") == "VALIDATION_ERROR"
    assert [code("x", sqlstate) for sqlstate in ("P0002", "42501", "55000", "55P03", "XX000")] == [
      "NOT_FOUND",
      "DB_PERMISSION_DENIED",
      "CONFLICT",
      "TRANSIENT_ERROR",
      "XX000",
    ]


class TestCreateAccounts:
  async def _accounts(self, session: AsyncSession, company: UUID) -> dict[str, tuple[Any, ...]]:
    rows = await session.execute(
      text("SELECT account_number, account_name, account_type, normal_balance, account_class, account_group FROM chart_of_accounts WHERE company_id = :c"),
      {"c": company},
    )
    return {row[0]: tuple(row[1:]) for row in rows}

  async def test_requires_a_signed_in_writer(self, app: FastAPI, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    body = {"accounts": [{"number": "1930", "name": "Företagskonto"}]}
    assert (await anonymous(app, "POST", CREATE, json=body)).status_code == 401
    await as_viewer(session, company, user)
    assert (await client.post(CREATE, json=body)).status_code == 403

  @pytest.mark.parametrize("body", [{"accounts": []}, None, {}, {"accounts": [None]}, {"accounts": [{"number": "1930"}]}])
  async def test_refuses_an_empty_or_malformed_list(self, client: httpx.AsyncClient, company: UUID, body: Any) -> None:
    response = await client.post(CREATE, content=json.dumps(body), headers={"Content-Type": "application/json"})
    assert _code(response) == (400, "VALIDATION_ERROR")

  @pytest.mark.parametrize("number", ["999", "193000", "19A0", 1930])
  async def test_creates_nothing_when_one_account_is_invalid(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, number: Any) -> None:
    before = await self._accounts(session, company)
    response = await client.post(CREATE, json={"accounts": [{"number": "1937", "name": "Bank"}, {"number": number, "name": "Invalid"}]})
    assert response.status_code == 400
    assert response.json()["error"]["details"]["issues"][0]["field"] == "accounts.1.number"
    assert await self._accounts(session, company) == before

  @pytest.mark.parametrize("number", ["999", "193000"])
  async def test_names_the_refused_source_account(self, client: httpx.AsyncClient, company: UUID, number: str) -> None:
    error = (await client.post(CREATE, json={"accounts": [{"number": "1930", "name": "Bank"}, {"number": number, "name": "Source"}]})).json()["error"]
    assert error["details"]["issues"][0]["sourceAccount"] == number
    assert error["message"] == f"Källkonto {number}: Kontot kunde inte skapas. Välj ett målkonto med exakt fyra siffror i kontomappningen."
    assert (
      error["message_en"]
      == f"Source account {number}: The account could not be created. Select a target account with exactly four digits in the account mapping step."
    )

  @pytest.mark.parametrize("number", ["9" * 41, "<script>alert(1)</script>", 1930])
  async def test_does_not_echo_anything_else(self, client: httpx.AsyncClient, company: UUID, number: Any) -> None:
    response = await client.post(CREATE, json={"accounts": [{"number": number, "name": "Source"}]})
    assert response.status_code == 400
    error = response.json()["error"]
    assert "sourceAccount" not in error["details"]["issues"][0]
    assert str(number) not in error["message"] + error["message_en"]

  async def test_refuses_malformed_json(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert _code(await client.post(CREATE, content="{broken", headers={"Content-Type": "application/json"})) == (400, "VALIDATION_ERROR")

  async def test_creates_the_missing_accounts_and_leaves_the_others(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    wanted = {
      "1937": ("asset", "debit"),
      "2019": ("equity", "credit"),
      "2197": ("liability", "credit"),
      "2997": ("liability", "credit"),
      "3997": ("revenue", "credit"),
      "7997": ("expense", "debit"),
      "8317": ("revenue", "credit"),
      "8997": ("expense", "debit"),
      "9999": ("expense", "debit"),
    }
    await session.execute(text("DELETE FROM chart_of_accounts WHERE company_id = :c AND account_number = ANY(:n)"), {"c": company, "n": list(wanted)})
    body = {"accounts": [{"number": number, "name": f"Konto {number}"} for number in wanted]}
    response = await client.post(CREATE, json=body)
    assert (response.status_code, response.json()) == (200, {"success": True, "created": 9, "message": "Created 9 new accounts"})
    created = await self._accounts(session, company)
    assert {n: created[n] for n in wanted} == {n: (f"Konto {n}", *kind, int(n[0]), n[:2]) for n, kind in wanted.items()}

    body["accounts"][0]["name"] = "Nytt namn"
    assert (await client.post(CREATE, json=body)).json()["created"] == 0
    assert (await self._accounts(session, company))["1937"][0] == "Konto 1937"

  async def test_says_how_many_batches_were_created_before_one_failed(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("DELETE FROM chart_of_accounts WHERE company_id = :c AND account_number LIKE '9%'"), {"c": company})
    await session.execute(text("ALTER TABLE chart_of_accounts ADD CONSTRAINT refuse_9250 CHECK (account_number <> '9250') NOT VALID"))
    body = {"accounts": [{"number": str(9001 + i), "name": "x"} for i in range(250)]}
    response = await client.post(CREATE, json=body)
    assert (response.status_code, response.json()["created"]) == (500, 200)
    assert response.json()["error"].startswith("Kunde inte skapa konton (batch 3): ")
    assert response.json()["error"].endswith(". 200 konton skapades innan felet.")


class Submissions:
  def __init__(self) -> None:
    self.calls: list[dict[str, Any]] = []
    self.refusal: Exception | None = None

  async def submit(self, session: AsyncSession, company_id: UUID, user_id: UUID, content: str, mappings: Any, options: Any, file: Any = None) -> dict[str, Any]:
    self.calls.append({"company": company_id, "user": user_id, "content": content, "mappings": mappings, "options": options, "file": file})
    if self.refusal is not None:
      raise self.refusal
    return {"id": UUID(MISSING), "job_state": "queued"}


@pytest.fixture
def submissions(monkeypatch: pytest.MonkeyPatch) -> Submissions:
  fake = Submissions()
  monkeypatch.setattr(service, "submit_sie_job", fake.submit)
  fake_if_stubbed(monkeypatch, service, "decode_sie_file", lambda data: data.decode())
  return fake


def _mapping(source: str, target: Any = None) -> dict[str, Any]:
  return {
    "sourceAccount": source,
    "targetAccount": source if target is None else target,
    "sourceName": "Account",
    "targetName": "Account",
    "confidence": 1,
    "matchType": "manual",
    "isOverride": False,
  }


async def _execute(
  client: httpx.AsyncClient, name: str = "small.se", content: str = HEADER, *, mappings: Any = (), options: Any = None, **fields: str
) -> httpx.Response:
  data = dict(fields)
  if mappings is not None:
    data["mappings"] = json.dumps(list(mappings))
  if options is not None:
    data["options"] = json.dumps(options)
  return await client.post(EXECUTE, files={"file": (name, content.encode())}, data=data)


class TestExecute:
  async def test_requires_a_signed_in_writer(
    self, app: FastAPI, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, submissions: Submissions
  ) -> None:
    assert (await anonymous(app, "POST", EXECUTE, files={"file": ("a.se", b"x")})).status_code == 401
    await as_viewer(session, company, user)
    assert (await _execute(client)).status_code == 403
    assert submissions.calls == []

  async def test_refuses_a_missing_misnamed_empty_or_oversized_file(
    self, client: httpx.AsyncClient, company: UUID, submissions: Submissions, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    assert _code(await client.post(EXECUTE, data={"mappings": "[]"})) == (400, "SIE_PARSE_NO_FILE")
    for name in ("bok", "bok.txt"):
      assert _code(await _execute(client, name)) == (400, "SIE_PARSE_INVALID_TYPE")
    assert _code(await _execute(client, content="")) == (400, "SIE_PARSE_EMPTY")
    monkeypatch.setattr(import_endpoints, "FILE_BYTES", len(HEADER) - 1)
    assert _code(await _execute(client)) == (400, "SIE_PARSE_FILE_TOO_LARGE")
    assert submissions.calls == []

  async def test_names_bad_options_before_unreadable_mappings(self, client: httpx.AsyncClient, company: UUID, submissions: Submissions) -> None:
    async def send(options: str) -> httpx.Response:
      return await client.post(EXECUTE, files={"file": ("small.se", HEADER.encode())}, data={"mappings": "{not json", "options": options})

    named, unreadable = await send('{"importTransactions": "ja"}'), await send("{}")
    assert (_code(named), _code(unreadable)) == ((400, "VALIDATION_ERROR"),) * 2
    assert "importTransactions" in named.text
    assert "importTransactions" not in unreadable.text
    assert submissions.calls == []

  async def test_accepts_a_file_and_leaves_the_work_to_the_worker(
    self, client: httpx.AsyncClient, company: UUID, user: User, submissions: Submissions, queue: JobQueueManager
  ) -> None:
    response = await _execute(client, "BOK.SIE")
    assert response.status_code == 202
    url = f"/api/import/sie/{MISSING}"
    assert response.json() == {"data": {"importId": MISSING, "state": "queued", "statusUrl": url}}
    assert (response.headers["location"], response.headers["retry-after"]) == (url, "2")
    [call] = submissions.calls
    assert (call["company"], call["user"], call["content"], call["mappings"]) == (company, user.id, HEADER, [])
    assert (call["options"]["filename"], call["file"].name, call["file"].content) == ("BOK.SIE", "BOK.SIE", HEADER.encode())
    assert (call["options"]["importTransactions"], call["options"]["onExistingPeriod"]) == (True, "block")
    assert _queued(queue) == [("sie.run_import", (MISSING,))]

  async def test_reads_a_file_uploaded_to_storage_under_the_active_company_only(
    self, client: httpx.AsyncClient, company: UUID, submissions: Submissions, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.common.file_storage import LocalFileStorage
    from api.sie import intake

    storage = LocalFileStorage(tmp_path)
    monkeypatch.setattr(intake, "file_storage", lambda: storage)
    path = f"{company}/sie-intake/{uuid4()}.se"
    await storage.put(f"sie-files/{path}", HEADER.encode(), "text/plain")

    async def send(storage_path: str, filename: str = "stor.se") -> httpx.Response:
      return await client.post(EXECUTE, data={"storagePath": storage_path, "filename": filename, "mappings": "[]"})

    assert (await send(path)).status_code == 202
    assert (submissions.calls[0]["file"].name, submissions.calls[0]["content"]) == ("stor.se", HEADER)
    foreign = f"{uuid4()}/sie-intake/{uuid4()}.se"
    await storage.put(f"sie-files/{foreign}", HEADER.encode(), "text/plain")
    invalid = "Importens uppladdningslänk eller filnamn är ogiltigt."
    for storage_path, filename, sentence in (
      (foreign, "stor.se", invalid),
      (f"{company}/sie-intake/../{uuid4()}.se", "stor.se", invalid),
      (path, "stor.txt", invalid),
      (f"{company}/sie-intake/{uuid4()}.se", "stor.se", "Den uppladdade SIE-filen hittades inte."),
    ):
      response = await send(storage_path, filename)
      assert (_code(response), response.json()["error"]["message"]) == ((400, "VALIDATION_ERROR"), sentence)
    assert len(submissions.calls) == 1

  @pytest.mark.parametrize("target", ["999", "99999", "99A9", 9999])
  async def test_refuses_a_malformed_target_account(self, client: httpx.AsyncClient, company: UUID, submissions: Submissions, target: Any) -> None:
    response = await _execute(client, mappings=[_mapping("9999", target)])
    assert _code(response) == (400, "VALIDATION_ERROR")
    [issue] = response.json()["error"]["details"]["issues"]
    assert (issue["field"], issue["sourceAccount"]) == ("0.targetAccount", "9999")
    assert submissions.calls == []

  async def test_names_every_invalid_source_mapping(self, client: httpx.AsyncClient, company: UUID, submissions: Submissions) -> None:
    response = await _execute(client, mappings=[_mapping("999"), _mapping("193000")])
    assert _code(response) == (400, "VALIDATION_ERROR")
    error = response.json()["error"]
    for part in ("Källkonto 999", "Källkonto 193000", "måste ha exakt fyra siffror"):
      assert part in error["message"]
    for part in ("Source account 193000", "four digits"):
      assert part in error["message_en"]
    assert submissions.calls == []

  @pytest.mark.parametrize("field", ["options", "mappings"])
  async def test_refuses_malformed_json(self, client: httpx.AsyncClient, company: UUID, submissions: Submissions, field: str) -> None:
    assert _code(await client.post(EXECUTE, files={"file": ("a.se", HEADER.encode())}, data={field: "{broken"})) == (400, "VALIDATION_ERROR")
    assert submissions.calls == []

  async def test_accepts_a_custom_account_created_during_the_preview(self, client: httpx.AsyncClient, company: UUID, submissions: Submissions) -> None:
    created = await client.post(CREATE, json={"accounts": [{"number": "9999", "name": "Custom account"}]})
    assert (created.status_code, created.json()["created"]) == (200, 1)
    mappings = [_mapping(number) for number in ("9999", "1930", "3001")]
    assert (await _execute(client, "custom-account.se", mappings=mappings)).status_code == 202
    assert [{key: sent[key] for key in _mapping("9999")} for sent in submissions.calls[0]["mappings"]] == mappings

  async def test_passes_the_confirmation_and_only_used_accounts_through(self, client: httpx.AsyncClient, company: UUID, submissions: Submissions) -> None:
    assert (await _execute(client, options={"confirmOrgNumberMismatch": True, "onlyUsedAccounts": True})).status_code == 202
    options = submissions.calls[0]["options"]
    assert (options["confirmOrgNumberMismatch"], options["onlyUsedAccounts"]) == (True, True)
    assert (await _execute(client, options={"onlyUsedAccounts": "yes"})).status_code == 400
    assert len(submissions.calls) == 1

  async def test_suggests_the_mapping_when_none_is_supplied(
    self, client: httpx.AsyncClient, company: UUID, submissions: Submissions, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    stored = [{"source_account": "9999", "target_account": "9999"}]

    async def load(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
      assert company_id == company
      return stored

    seen: list[Any] = []

    def suggest(parsed: Any, targets: list[dict[str, Any]], previous: Any = None) -> dict[str, Any]:
      seen.append((parsed, any(t["account_number"] == "2999" for t in targets), previous))
      return {"mappings": [{**_mapping("9999", "2999"), "matchType": "class"}]}

    monkeypatch.setattr(service, "load_mappings", load)
    monkeypatch.setattr(service, "parse_sie_file", lambda content: ("parsed", content))
    monkeypatch.setattr(service, "suggest_sie_mappings", suggest)
    assert (await _execute(client, mappings=None, options={"onlyUsedAccounts": True})).status_code == 202
    assert seen == [(("parsed", HEADER), True, stored)]
    [sent] = submissions.calls[0]["mappings"]
    assert (sent["targetAccount"], sent["matchType"]) == ("2999", "class")

  async def test_answers_an_imported_year_with_409(self, client: httpx.AsyncClient, company: UUID, submissions: Submissions, queue: JobQueueManager) -> None:
    submissions.refusal = import_jobs.job_database_error("Existing SIE import requires reviewed replacement or reconciliation", "55000")
    assert _code(await _execute(client)) == (409, "SIE_IMPORT_PERIOD_ALREADY_IMPORTED")
    assert _queued(queue) == []

  async def test_answers_a_year_with_a_booked_opening_balance_with_the_databases_sentence(
    self, client: httpx.AsyncClient, company: UUID, submissions: Submissions
  ) -> None:
    sentence = "Räkenskapsåret 2026-01-01 till 2026-12-31 har redan en bokförd ingående balans (verifikation A1, 2026-01-01)."
    submissions.refusal = import_jobs.job_database_error(f"SIE_IMPORT_PERIOD_HAS_OPENING_BALANCE: {sentence}", "55000")
    response = await _execute(client)
    assert _code(response) == (409, "SIE_IMPORT_PERIOD_HAS_OPENING_BALANCE")
    error = response.json()["error"]
    assert error["message"] == sentence
    assert error["remediation"]["tool"] == "gnubok_import_sie"
    assert error["remediation"]["args"]["import_opening_balances"] is False

  @pytest.mark.parametrize("marked", [True, False])
  async def test_answers_with_the_validators_own_sentence(self, client: httpx.AsyncClient, company: UUID, submissions: Submissions, marked: bool) -> None:
    """A klarmarkerat year raises a plain error marked user-facing; the validator raises its own class."""
    sentence = "SIE-verifikation LESSLIE3 (2025-01-02) ligger utanför räkenskapsåret."
    submissions.refusal = user_facing(ValueError(sentence)) if marked else import_jobs.SIEJobValidationError(sentence)
    response = await _execute(client)
    assert _code(response) == (400, "VALIDATION_ERROR")
    assert (response.json()["error"]["message"], response.json()["error"]["message_en"]) == (sentence, sentence)

  async def test_keeps_the_registrys_text_for_a_refusal_with_its_own_code(self, client: httpx.AsyncClient, company: UUID, submissions: Submissions) -> None:
    code, details = "SIE_IMPORT_UNSUPPORTED_ACCOUNT_CLASS", {"account_numbers": ["9999"]}
    submissions.refusal = import_jobs.SIEJobValidationError("Målkonton 9999 stöds inte.", code, details)
    response = await _execute(client)
    assert _code(response) == (400, code)
    error = response.json()["error"]
    assert ("1000-8999" in error["message"], "1000-8999" in error["message_en"], error["details"]) == (True, True, details)

    submissions.refusal = import_jobs.SIEJobValidationError("Fel företag.", "SIE_IMPORT_ORG_NUMBER_MISMATCH", {"file_org_number": "556677-8899"})
    assert _code(await _execute(client)) == (409, "SIE_IMPORT_ORG_NUMBER_MISMATCH")

    submissions.refusal = user_facing(import_jobs.SIEJobValidationError("Egen mening.", code), code)
    spoken = (await _execute(client)).json()["error"]
    assert (spoken["message"], "1000-8999" in spoken["message_en"]) == ("Egen mening.", True)


class TestExecuteThroughTheRealSubmission:
  """The cases that run submitSIEJob and the upload's own mapping decision for real."""

  @pytest.fixture(autouse=True)
  def admitted(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SIE_IMPORT_JOBS", "true")

  async def _nothing_admitted(self, session: AsyncSession, company: UUID) -> bool:
    return (await session.execute(text("SELECT count(*) FROM sie_imports WHERE company_id = :c"), {"c": company})).scalar_one() == 0

  async def test_refuses_amounts_on_a_class_9_account(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    content = f'{HEADER}\n#VER A 1 20260201 "Sale"\n{{\n#TRANS 1930 {{}} 100\n#TRANS 9999 {{}} -100\n}}'
    response = await _execute(client, "custom.se", content, mappings=[_mapping("1930"), _mapping("9999")])
    assert _code(response) == (400, "SIE_IMPORT_UNSUPPORTED_ACCOUNT_CLASS")
    error = response.json()["error"]
    assert ("1000-8999" in error["message"], "1000-8999" in error["message_en"]) == (True, True)
    assert error["details"] == {"account_numbers": ["9999"]}
    assert await self._nothing_admitted(session, company)

  async def test_refuses_another_organisations_file(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await session.execute(
      text(
        "INSERT INTO company_settings (user_id, company_id, org_number) VALUES (:u, :c, '5599887766') "
        + "ON CONFLICT (company_id) DO UPDATE SET org_number = EXCLUDED.org_number"
      ),
      {"u": user.id, "c": company},
    )
    content = (
      '#SIETYP 4\n#FNAMN "Other AB"\n#ORGNR 556677-8899\n#RAR 0 20260101 20261231\n' + '#VER A 1 20260201 "Sale"\n{\n#TRANS 1930 {} 100\n#TRANS 3001 {} -100\n}'
    )
    response = await _execute(client, "other.se", content, mappings=[_mapping("1930"), _mapping("3001")])
    assert _code(response) == (409, "SIE_IMPORT_ORG_NUMBER_MISMATCH")
    details = response.json()["error"]["details"]
    assert (details["file_org_number"], details["company_org_number"], details["file_company_name"]) == ("556677-8899", "5599887766", "Other AB")
    assert await self._nothing_admitted(session, company)

  async def test_overrides_a_stored_class_9_mapping(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    submissions = Submissions()
    monkeypatch.setattr(service, "submit_sie_job", submissions.submit)
    await session.execute(
      text(
        "INSERT INTO sie_account_mappings (user_id, company_id, source_account, source_name, target_account, confidence, match_type) "
        + "VALUES (:u, :c, '9999', 'OBS', '9999', 1, 'exact')"
      ),
      {"u": user.id, "c": company},
    )
    content = f'{HEADER}\n#KONTO 1930 "Bank"\n#KONTO 9999 "OBS"\n' + '#VER A 1 20260201 "Okänd inbetalning"\n{\n#TRANS 1930 {} 100\n#TRANS 9999 {} -100\n}'
    assert (await _execute(client, "no-mappings.se", content, mappings=None)).status_code == 202
    sent = {mapping["sourceAccount"]: mapping for mapping in submissions.calls[0]["mappings"]}
    assert (sent["9999"]["targetAccount"], sent["9999"]["matchType"], sent["1930"]["targetAccount"]) == ("2999", "class", "1930")


class TestHolds:
  async def test_answers_401_when_unauthenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", HOLDS)).status_code == 401

  async def test_lists_held_years_and_years_to_review(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, year: UUID) -> None:
    empty = await client.get(HOLDS)
    assert (empty.status_code, empty.json(), empty.headers["cache-control"]) == (200, {"data": []}, "no-store")
    held_by = await _import(session, company, user, status="pending", job_state="running", fiscal_period_id=year)
    await session.execute(text("UPDATE fiscal_periods SET import_hold = :i WHERE id = :p"), {"i": held_by, "p": year})
    review = await insert_fiscal_period(session, user.id, company, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
    token = str(uuid4())
    await session.execute(
      text(
        "UPDATE fiscal_periods SET opening_balance_review_token = :t, opening_balance_review_import_id = :i, opening_balance_review_reason = 'import' "
        + "WHERE id = :p"
      ),
      {"t": token, "i": held_by, "p": review},
    )
    # Oldest first. A flagged year without an IB verifikat of its own says so (crm#1099).
    assert (await client.get(HOLDS)).json()["data"] == [
      {"id": str(review), "name": "2025", "import_hold": None, "opening_balance_review_token": token, "opening_balance_entry_id": None},
      {"id": str(year), "name": "2026", "import_hold": held_by, "opening_balance_review_token": None, "opening_balance_entry_id": None},
    ]


class TestList:
  async def test_answers_401_when_unauthenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", LIST)).status_code == 401

  async def test_lists_the_companys_imports_newest_first(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await _import(session, await _other_company(session), user)
    older = await _import(session, company, user, status="undone", created_at=datetime(2026, 7, 1, tzinfo=UTC))
    # Two of one moment: the id keeps them in the same order on every page.
    same = sorted([await _import(session, company, user, created_at=datetime(2026, 8, 1, tzinfo=UTC)) for _ in range(2)], reverse=True)
    body = (await client.get(LIST)).json()
    assert [row["id"] for row in body["data"]] == [*same, older]
    assert (body["count"], body["limit"], body["offset"]) == (3, 20, 0)

  async def test_sends_only_what_the_history_renders(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    result = {"repairOutcome": "stopped", "support_removal": {"removed_at": "2026-11-21T08:00:00Z"}, "large": "x" * 100}
    import_id = await _import(session, company, user)
    await session.execute(text("UPDATE sie_imports SET job_result = CAST(:r AS jsonb) WHERE id = :i"), {"r": json.dumps(result), "i": import_id})
    [row] = (await client.get(LIST)).json()["data"]
    assert (row["repair_outcome"], row["removed_at"]) == ("stopped", "2026-11-21T08:00:00Z")
    columns = "id filename fiscal_year_start fiscal_year_end transactions_count status job_state job_kind imported_at created_at repair_outcome removed_at"
    assert set(row) == set(columns.split())

  async def test_filters_by_status_and_pages(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    ids = [await _import(session, company, user, status="completed", created_at=datetime(2026, 1, 20 - i, tzinfo=UTC)) for i in range(4)]
    await _import(session, company, user, status="failed")
    body = (await client.get(LIST, params={"status": "completed", "limit": "2", "offset": "1"})).json()
    assert [row["id"] for row in body["data"]] == ids[1:3]
    assert (body["count"], body["limit"], body["offset"]) == (4, 2, 1)
    # An unreadable number is no limit.
    unlimited = (await client.get(LIST, params={"limit": "x"})).json()
    assert (len(unlimited["data"]), unlimited["limit"]) == (5, None)

  async def test_answers_500_in_swedish_on_a_database_error(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await session.execute(text("ALTER TABLE sie_imports RENAME COLUMN filename TO hidden"))
    response = await client.get(LIST)
    assert response.status_code == 500
    assert response.json() == {"error": "Något gick fel. Försök igen, och kontakta support om det fortsätter."}

  async def test_answers_500_for_an_offset_past_the_total(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    # PostgREST refused such a range (416, PGRST103), which the TS route answered as its 500; an offset at the total is an
    # empty page.
    for i in range(2):
      await _import(session, company, user, status="completed", created_at=datetime(2026, 1, 20 - i, tzinfo=UTC))
    await _import(session, company, user, status="failed")
    at_the_total = await client.get(LIST, params={"status": "completed", "offset": "2"})
    past_it = await client.get(LIST, params={"status": "completed", "offset": "3"})
    assert (at_the_total.status_code, at_the_total.json()) == (200, {"data": [], "count": 2, "limit": 20, "offset": 2})
    assert (past_it.status_code, past_it.json()) == (500, {"error": "Något gick fel. Försök igen, och kontakta support om det fortsätter."})


class TestUpload:
  async def test_requires_a_signed_in_writer(self, app: FastAPI, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    body = {"filename": "large.se", "size": 1024}
    assert (await anonymous(app, "POST", UPLOAD, json=body)).status_code == 401
    await as_viewer(session, company, user)
    assert (await client.post(UPLOAD, json=body)).status_code == 403

  async def test_reserves_one_upload_under_the_company_that_execute_then_reads(
    self, client: httpx.AsyncClient, company: UUID, submissions: Submissions
  ) -> None:
    response = await client.post(UPLOAD, json={"filename": "large.se", "size": 50 * 1024 * 1024})
    assert response.status_code == 201
    path, token = response.json()["data"]["path"], response.json()["data"]["token"]
    prefix = f"{company}/sie-intake/"
    assert path.startswith(prefix)
    assert UUID(path.removeprefix(prefix).removesuffix(".se"))

    async def put(key: str, credential: str, content: str = HEADER, bucket: str = "sie-files") -> int:
      return (await client.put(f"/storage/v1/object/upload/sign/{bucket}/{key}", params={"token": credential}, content=content.encode())).status_code

    # The token opens this path in this bucket, once.
    assert await put(f"{prefix}{uuid4()}.se", token) == 400
    assert await put(path, "") == 400
    assert await put(path, token, bucket="documents") == 400
    assert await put(path, token) == 200
    assert await put(path, token, "overwritten") == 409
    sent = await client.post(EXECUTE, data={"storagePath": path, "filename": "large.se", "mappings": "[]"})
    assert (sent.status_code, submissions.calls[0]["content"]) == (202, HEADER)

  @pytest.mark.parametrize("filename", ["bok.se", "BOK.SIE", "lon.si"])
  async def test_accepts_every_sie_extension(self, client: httpx.AsyncClient, company: UUID, filename: str) -> None:
    assert (await client.post(UPLOAD, json={"filename": filename, "size": 1024})).status_code == 201

  @pytest.mark.parametrize(
    "body",
    [
      {"filename": "bok", "size": 1024},
      {"filename": "bok.txt", "size": 1024},
      {"filename": "bok.se.pdf", "size": 1024},
      {"filename": "large.se", "size": 50 * 1024 * 1024 + 1},
      {"filename": "bok.se", "size": 0},
      {"filename": "bok.se", "size": 1.5},
      {"filename": "bok.se"},
    ],
  )
  async def test_refuses_a_misnamed_or_oversized_file_before_a_token(self, client: httpx.AsyncClient, company: UUID, body: dict[str, Any]) -> None:
    assert _code(await client.post(UPLOAD, json=body)) == (400, "VALIDATION_ERROR")

  async def test_a_large_upload_passes_the_body_backstop(self) -> None:
    from api.middlewares import body_limit

    assert body_limit("/storage/v1/object/upload/sign/sie-files/a.se") > 50 * 1024 * 1024


class TestOpeningBalanceVouchers:
  """Fortknox-only: the review step's browser read of the year's posted opening-balance vouchers."""

  URL = "/import/sie/opening-balance-vouchers"
  YEAR = {"from_date": "2026-01-01", "to_date": "2026-12-31"}

  async def test_answers_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", self.URL, params=self.YEAR)).status_code == 401

  @pytest.mark.parametrize("params", [{}, {"from_date": "2026-01-01"}, {"from_date": "2026-02-31", "to_date": "2026-12-31"}])
  async def test_answers_400_without_a_real_year(self, client: httpx.AsyncClient, company: UUID, params: dict[str, str]) -> None:
    assert (await client.get(self.URL, params=params)).status_code == 400

  async def test_answers_the_posted_opening_balances_of_the_year_alone(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    async def books(company_id: UUID, start: date, end: date) -> Seeded:
      return Seeded(
        user_id=user.id,
        company_id=company_id,
        fiscal_period_id=await insert_fiscal_period(session, user.id, company_id, period_start=start, period_end=end, name=str(start.year)),
      )

    this = await books(company, date(2026, 1, 1), date(2026, 12, 31))
    before = await books(company, date(2025, 1, 1), date(2025, 12, 31))
    other = await seed_company(session)
    await insert_posted_journal_entry(session, this, voucher_number=1, source_type="opening_balance", entry_date=date(2026, 1, 1))
    await insert_posted_journal_entry(session, this, voucher_number=2, source_type="manual", entry_date=date(2026, 1, 1))
    await insert_draft_journal_entry(session, this, source_type="opening_balance", entry_date=date(2026, 1, 1))
    await insert_posted_journal_entry(session, before, voucher_number=1, source_type="opening_balance", entry_date=date(2025, 1, 1))
    await insert_posted_journal_entry(session, other, voucher_number=1, source_type="opening_balance", entry_date=date(2026, 1, 1))
    res = await client.get(self.URL, params=self.YEAR)
    assert (res.status_code, res.json()) == (200, {"data": [{"import_batch_id": None}]})
