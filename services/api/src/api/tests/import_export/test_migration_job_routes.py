"""Ports of src/extensions/general/arcim-migration/lib/__tests__/migration-job-routes.test.ts and migration-job-review.test.ts:
starting, following, retrying and accepting a background register import. The jobs, their records and the RPCs behind the
routes are the real ones (the TS mocked them); the provider's identity lookup and the worker nudge are replaced."""

from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import dramatiq
import pytest
from api.common.js_json import js_stringify
from api.common.structured_errors import get_error_entry
from api.migration_providers import migration_job_routes, migration_jobs, provider_client, service
from api.migration_providers.migration_job_routes import accept, create, read, read_migration_status, retry, run
from api.migration_providers.migration_payload import seal_migration_payload
from api.migration_providers.provider_client import ProviderCompanyMismatchError
from api.models.user import User
from api.parties.rpc import RpcError
from api.tests.import_export.arcim import (
  Fake,
  Fakes,
  context,
  insert_consent,
  insert_row,
  insert_sie_import,
  insert_token,
  json_of,
  make_request,
  visma_module_refusal,
)
from api.tests.import_export.provider_dtos import provider_dto
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

pytestmark = pytest.mark.asyncio

URL = "http://localhost/extensions/ext/arcim-migration/migration-jobs"
YEAR = {"start": "2025-01-01", "end": "2025-12-31"}
TAKEN = "MIGRATION_INVOICE_NUMBER_TAKEN"


def error_of(response: Response) -> tuple[int, str]:
  return response.status_code, json_of(response)["error"]["code"]


def message_of(code: str) -> str:
  entry = get_error_entry(code)
  assert entry is not None
  return entry.message_sv


class Wizard:
  """The member of a company calling the job routes."""

  def __init__(self, session: AsyncSession, company_id: UUID, user: User, nudges: Fake) -> None:
    self.session, self.id, self.user, self.nudges = session, company_id, user, nudges
    self.ctx = context(session, user_id=user.id, company_id=company_id)

  async def post(self, handler: Any, body: Any) -> Response:
    return await handler(make_request(URL, method="POST", body=body), self.ctx)

  async def consent(self, **values: Any) -> str:
    consent = await insert_consent(self.session, self.id, **{"org_number": "556016-0680", **values})
    await insert_token(self.session, consent)
    return consent

  async def imported(self, start: date | None = date(2025, 1, 1), end: date | None = date(2025, 12, 31), **values: Any) -> None:
    await insert_sie_import(self.session, self.id, self.user.id, fiscal_year_start=start, fiscal_year_end=end, **values)

  async def job(self, **values: Any) -> UUID:
    row = {"provider": "bokio", "account_key": "5560160680", "resources": ["supplierInvoices"], "phase": "completed", "state": "needs_attention"}
    return await insert_row(self.session, "migration_jobs", company_id=self.id, user_id=self.user.id, **{**row, **values})

  async def chunk(self, job: UUID, source: str = "s-1", *, payload: str = "not-a-snapshot", receipt: Mapping[str, Any] | None = None, **values: Any) -> UUID:
    row = {"resource": "supplierInvoices", "resource_order": 4, "state": "needs_attention", "error_phase": "import", "error_code": TAKEN, **values}
    chunk = await insert_row(self.session, "migration_job_chunks", job_id=job, company_id=self.id, source_id=source, payload=payload, payload_hash="h", **row)
    await self.session.execute(
      text("UPDATE migration_job_chunks SET receipt = CAST(:r AS jsonb) WHERE id = :id"), {"r": js_stringify(receipt or {}), "id": chunk}
    )
    return chunk

  async def jobs(self) -> list[Any]:
    found = await self.session.execute(text("SELECT * FROM migration_jobs WHERE company_id = :c ORDER BY created_at"), {"c": self.id})
    return list(found.mappings())

  async def status(self, job: UUID) -> dict[str, Any]:
    status = await read_migration_status(self.ctx, str(job))
    assert status is not None
    return status


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
  fakes = Fakes(monkeypatch)
  fakes.patch(provider_client, "ensure_consent_source_identity", "present")
  return fakes


@pytest.fixture
def identity(fakes: Fakes) -> Fake:
  return fakes.ensure_consent_source_identity


@pytest.fixture
def nudged(monkeypatch: pytest.MonkeyPatch) -> list[str]:
  """The jobs the worker was nudged on after the commit."""
  sent: list[str] = []
  monkeypatch.setattr(service, "run_provider_migration_worker_after_commit", lambda job_id: sent.append(str(job_id)))
  return sent


@pytest.fixture
def wizard(session: AsyncSession, company: UUID, user: User, identity: Fake, nudged: list[str], monkeypatch: pytest.MonkeyPatch) -> Wizard:
  monkeypatch.setenv("PERSONNUMMER_ENCRYPTION_KEY", "migration-review-unit-test-only")
  return Wizard(session, company, user, identity)


class TestStartingAJob:
  @pytest.mark.parametrize(
    "body",
    [
      {"resources": []},
      {"resources": ["journalEntries"]},
      {"resources": ["customers"], "companyId": "foreign"},
      {"resources": ["customers"], "scope": {}},
      {"resources": ["supplierInvoices"], "allSupplierInvoices": "yes"},
      {"resources": ["customers"], "consentId": "not-a-uuid"},
    ],
  )
  async def test_validates_resources_and_rejects_a_client_supplied_company_or_scope(self, wizard: Wizard, body: dict[str, Any]) -> None:
    assert (await wizard.post(create, {"consentId": str(uuid4()), **body})).status_code == 400
    assert await wizard.jobs() == []

  async def test_does_not_enqueue_a_foreign_missing_or_revoked_consent(self, wizard: Wizard, session: AsyncSession, user: User, nudged: list[str]) -> None:
    await wizard.imported()
    foreign = await insert_consent(session, await make_company(session, user, active=False))
    for consent in (foreign, str(uuid4()), await wizard.consent(status=3)):
      assert error_of(await wizard.post(create, {"consentId": consent, "resources": ["customers"]})) == (404, "PROVIDER_CONSENT_NOT_FOUND")
    assert await wizard.jobs() == []
    assert nudged == []

  async def test_answers_202_with_a_durable_job_and_nudges_the_worker_on_it(self, wizard: Wizard, user: User, nudged: list[str], identity: Fake) -> None:
    await wizard.imported()
    await wizard.imported(date(2024, 1, 1), date(2024, 12, 31), status="failed")
    consent = await wizard.consent()
    response = await wizard.post(create, {"consentId": consent, "resources": ["salesInvoices", "customers", "customers"]})
    [job] = await wizard.jobs()
    assert (response.status_code, json_of(response)) == (202, {"data": {"jobId": str(job["id"])}})
    assert job["resources"] == ["customers", "salesInvoices"]
    assert (job["fiscal_year_scope"], str(job["consent_id"]), job["user_id"]) == (YEAR, consent, user.id)
    assert (job["provider"], job["account_key"], job["state"], job["phase"]) == ("fortnox", "5560160680", "queued", "discover")
    assert nudged == [str(job["id"])]
    assert identity.args == [(str(wizard.id), consent)]

  @pytest.mark.parametrize(
    ("body", "scope"),
    [
      ({"resources": ["supplierInvoices"], "allSupplierInvoices": True}, {**YEAR, "allSupplierInvoices": True}),
      ({"resources": ["customers"], "allSupplierInvoices": True}, YEAR),
      ({"resources": ["supplierInvoices"]}, YEAR),
    ],
  )
  async def test_puts_a_request_for_paid_supplier_invoices_on_the_scope_only_with_supplier_invoices(
    self, wizard: Wizard, body: dict[str, Any], scope: dict[str, Any]
  ) -> None:
    await wizard.imported()
    assert (await wizard.post(create, {"consentId": await wizard.consent(), **body})).status_code == 202
    assert (await wizard.jobs())[0]["fiscal_year_scope"] == scope

  async def test_has_no_scope_when_an_import_lacks_its_bounds(self, wizard: Wizard) -> None:
    await wizard.imported(None, None)
    assert (await wizard.post(create, {"consentId": await wizard.consent(), "resources": ["customers"]})).status_code == 202
    [job] = await wizard.jobs()
    assert job["fiscal_year_scope"] is None

  async def test_requires_a_completed_sie_import_and_says_so(self, wizard: Wizard) -> None:
    """2026-11-09: a new company started the fetch nine times without a ledger and read "Importen kunde inte fortsätta"."""
    response = await wizard.post(create, {"consentId": await wizard.consent(), "resources": ["customers"]})
    assert error_of(response) == (400, "PROVIDER_SIE_IMPORT_REQUIRED")
    assert json_of(response)["error"]["message"] == message_of("PROVIDER_SIE_IMPORT_REQUIRED")
    assert await wizard.jobs() == []

  async def test_refuses_with_422_and_creates_nothing_when_the_credentials_open_another_company(self, wizard: Wizard, identity: Fake) -> None:
    await wizard.imported()
    identity.answer = ProviderCompanyMismatchError("5560160680", "5567037485", "Annat Bolag AB")
    response = await wizard.post(create, {"consentId": await wizard.consent(), "resources": ["customers"]})
    assert error_of(response) == (422, "PROVIDER_COMPANY_MISMATCH")
    assert "Annat Bolag AB (org.nr 556703-7485)" in json_of(response)["error"]["message"]
    assert await wizard.jobs() == []

  async def test_leaves_a_failed_provider_lookup_to_the_rpc(self, wizard: Wizard, identity: Fake) -> None:
    await wizard.imported()
    identity.answer = RuntimeError("provider down")
    assert (await wizard.post(create, {"consentId": await wizard.consent(), "resources": ["customers"]})).status_code == 202

  async def test_answers_a_subscription_refusal_with_its_own_sentence(self, wizard: Wizard, identity: Fake, nudged: list[str]) -> None:
    """2026-11-05: Visma's "No access to module: api_standard" was left to the RPC and read as a missing identity."""
    await wizard.imported()
    identity.answer = visma_module_refusal()
    response = await wizard.post(create, {"consentId": await wizard.consent(provider="visma"), "resources": ["customers"]})
    assert json_of(response)["error"]["code"] == "PROVIDER_API_MODULE_INACTIVE"
    assert json_of(response)["error"]["message"] == message_of("PROVIDER_API_MODULE_INACTIVE")
    assert (await wizard.jobs(), nudged) == ([], [])

  async def test_logs_the_rpcs_code_on_a_409_not_just_the_status(self, wizard: Wizard, identity: Fake, nudged: list[str]) -> None:
    await wizard.imported()
    identity.answer = "unavailable"
    consent = await wizard.consent(org_number=None)
    response = await wizard.post(create, {"consentId": consent, "resources": ["customers"]})
    assert error_of(response) == (409, "MIGRATION_SOURCE_IDENTITY_MISSING")
    assert "lämnade inte ut företagets organisationsnummer" in json_of(response)["error"]["message"]
    facts = {"consentId": consent, "failure": "MIGRATION_SOURCE_IDENTITY_MISSING", "pgCode": "P0001"}
    assert wizard.ctx.log.of("warn") == [("create_provider_migration_job refused", facts)]
    assert nudged == []

  async def test_says_why_a_new_fetch_waits_for_the_open_one(self, wizard: Wizard, nudged: list[str]) -> None:
    """crm#2002."""
    await wizard.imported()
    consent = await wizard.consent()
    await wizard.post(create, {"consentId": consent, "resources": ["customers"]})
    response = await wizard.post(create, {"consentId": consent, "resources": ["salesInvoices"]})
    assert error_of(response) == (409, "MIGRATION_ALREADY_ACTIVE")
    assert json_of(response)["error"]["message"] == message_of("MIGRATION_ALREADY_ACTIVE")
    assert len(await wizard.jobs()) == len(nudged) == 1


class TestCreateProviderMigrationJob:
  """The RPC's own rules (create_provider_migration_job)."""

  async def ask(self, wizard: Wizard, consent: str, *, resources: tuple[str, ...] = ("customers",), scope: Any = None) -> dict[str, Any]:
    return await migration_jobs.create_provider_migration_job(wizard.session, wizard.id, wizard.user.id, consent, resources, scope)

  async def test_a_renewed_consent_of_the_same_source_takes_the_open_job_over(self, wizard: Wizard) -> None:
    await wizard.imported()
    job = await self.ask(wizard, await wizard.consent())
    renewed = await wizard.consent(org_number="5560160680")
    taken = await self.ask(wizard, renewed)
    assert (taken["id"], str(taken["consent_id"])) == (job["id"], renewed)
    with pytest.raises(RpcError, match="MIGRATION_ALREADY_ACTIVE"):
      await self.ask(wizard, renewed, scope=YEAR)
    with pytest.raises(RpcError, match="MIGRATION_ALREADY_ACTIVE"):
      await self.ask(wizard, await wizard.consent(org_number="556703-7485"))

  async def test_a_finished_job_does_not_hold_the_next(self, wizard: Wizard) -> None:
    await wizard.imported()
    done = await wizard.job(state="completed")
    assert (await self.ask(wizard, await wizard.consent()))["id"] != done

  async def test_an_account_without_an_org_number_is_keyed_on_its_tenant_id(self, wizard: Wizard) -> None:
    await wizard.imported()
    consent = await wizard.consent(org_number=" - ")
    await wizard.session.execute(text("UPDATE provider_consent_tokens SET provider_company_id = 'acct-9' WHERE consent_id = :c"), {"c": consent})
    assert (await self.ask(wizard, consent))["account_key"] == "acct-9"

  async def test_refuses_a_viewer_and_a_company_without_an_imported_ledger(self, wizard: Wizard) -> None:
    consent = await wizard.consent()
    with pytest.raises(RpcError, match="PROVIDER_SIE_IMPORT_REQUIRED"):
      await self.ask(wizard, consent)
    await wizard.imported()
    await wizard.session.execute(text("UPDATE company_members SET role = 'viewer' WHERE company_id = :c"), {"c": wizard.id})
    with pytest.raises(RpcError, match="MIGRATION_WRITE_FORBIDDEN"):
      await self.ask(wizard, consent)


class TestFollowingAJob:
  @pytest.mark.parametrize("handler", [run, retry])
  async def test_does_not_touch_an_inaccessible_job(self, wizard: Wizard, session: AsyncSession, user: User, nudged: list[str], handler: Any) -> None:
    foreign = await Wizard(session, await make_company(session, user, active=False), user, wizard.nudges).job()
    for job in (foreign, uuid4()):
      assert error_of(await wizard.post(handler, {"jobId": str(job)})) == (404, "NOT_FOUND")
      assert (await read(make_request(URL, params={"jobId": str(job)}), wizard.ctx)).status_code == 404
    assert nudged == []

  async def test_reads_the_latest_job_uncached_or_null(self, wizard: Wizard) -> None:
    nothing = await read(make_request(URL), wizard.ctx)
    assert (json_of(nothing), nothing.headers["cache-control"]) == ({"data": None}, "no-store")
    await wizard.job(state="completed", created_at=datetime.now(UTC) - timedelta(days=1))
    latest = await wizard.job(phase="import", state="running")
    data = json_of(await read(make_request(URL), wizard.ctx))["data"]
    assert (data["job"]["id"], data["job"]["phase"], data["counts"], data["issues"]) == (str(latest), "import", [], [])
    assert (await read(make_request(URL, params={"jobId": "nonsense"}), wizard.ctx)).status_code == 400

  async def test_a_nudge_runs_the_named_job(self, wizard: Wizard, nudged: list[str]) -> None:
    job = await wizard.job(phase="import", state="running")
    assert (await wizard.post(run, {"jobId": str(job)})).status_code == 202
    assert nudged == [str(job)]


@pytest.mark.parametrize("handler", [run, retry])
async def test_an_explicit_null_consent_is_refused(wizard: Wizard, nudged: list[str], handler: Any) -> None:
  await wizard.imported()
  job = await wizard.job(state="needs_attention")
  response = await wizard.post(handler, {"jobId": str(job), "consentId": None})
  assert response.status_code == 400
  assert "consentId" in bytes(response.body).decode()
  assert nudged == []


class TestRetryingAJob:
  async def test_does_not_create_a_new_import_for_a_finished_job_with_a_renewed_consent(self, wizard: Wizard, nudged: list[str]) -> None:
    await wizard.imported()
    job = await wizard.job(state="completed")
    response = await wizard.post(retry, {"jobId": str(job), "consentId": await wizard.consent(provider="bokio")})
    assert error_of(response) == (409, "MIGRATION_NOT_RETRYABLE")
    assert (len(await wizard.jobs()), nudged) == (1, [])

  async def test_fills_the_identity_of_a_renewed_consent_before_resuming_the_job_with_it(self, wizard: Wizard, identity: Fake, nudged: list[str]) -> None:
    await wizard.imported()
    job = await wizard.job(phase="import")
    consent = await wizard.consent(provider="bokio")
    assert (await wizard.post(retry, {"jobId": str(job), "consentId": consent})).status_code == 202
    assert identity.args == [(str(wizard.id), consent)]
    [row] = await wizard.jobs()
    assert (str(row["consent_id"]), row["state"], row["phase"]) == (consent, "queued", "import")
    assert nudged == [str(job)]

  async def test_refuses_a_renewed_consent_of_another_source(self, wizard: Wizard, nudged: list[str]) -> None:
    await wizard.imported()
    job = await wizard.job()
    response = await wizard.post(retry, {"jobId": str(job), "consentId": await wizard.consent(provider="visma")})
    assert error_of(response) == (409, "MIGRATION_RECONNECT_MISMATCH")
    assert ((await wizard.jobs())[0]["state"], nudged) == ("needs_attention", [])

  async def test_sends_each_failed_record_back_to_the_phase_it_failed_in_and_keeps_its_code(self, wizard: Wizard) -> None:
    job = await wizard.job(failures=3, error_code="MIGRATION_RETRY")
    phases = {"import": "pending", "link": "imported", "reconcile": "linked", "settle": "planned"}
    for phase in phases:
      await wizard.chunk(job, phase, error_phase=phase)
    await wizard.chunk(job, "done", state="done", error_phase=None, error_code=None)
    assert (await wizard.post(retry, {"jobId": str(job)})).status_code == 202
    found = await wizard.session.execute(text("SELECT source_id, state, error_code, receipt ->> 'previous_error_code' AS previous FROM migration_job_chunks"))
    rows = {row.source_id: (row.state, row.error_code, row.previous) for row in found}
    assert rows == {phase: (state, None, TAKEN) for phase, state in phases.items()} | {"done": ("done", None, None)}
    [row] = await wizard.jobs()
    assert (row["state"], row["phase"], row["failures"], row["error_code"]) == ("queued", "import", 0, None)

  async def test_judges_again_the_invoices_declined_before_more_years_were_imported(self, wizard: Wizard) -> None:
    """crm#2002."""
    job = await wizard.job()
    declined = {"state": "skipped", "error_phase": None, "error_code": None, "receipt": {"reason": "outsideFiscalYears"}}
    stale = await wizard.chunk(job, "stale", **declined)
    other = await wizard.chunk(job, "other", **{**declined, "receipt": {"reason": "duplicate"}})
    assert (await wizard.status(job))["review"]["staleOutsideYears"] == 0
    await wizard.imported(imported_at=datetime.now(UTC) + timedelta(hours=1))
    status = await wizard.status(job)
    assert (status["review"]["staleOutsideYears"], status["counts"][0]["outside_years_stale"]) == (1, 1)
    assert (await wizard.post(retry, {"jobId": str(job)})).status_code == 202
    states = {row.id: row.state for row in await wizard.session.execute(text("SELECT id, state FROM migration_job_chunks"))}
    assert states == {stale: "pending", other: "skipped"}


class TestAcceptingAReviewedImport:
  @pytest.mark.parametrize("body", [{}, {"jobId": "not-a-uuid"}, {"jobId": str(uuid4()), "companyId": "foreign"}])
  async def test_validates_the_body(self, wizard: Wizard, body: dict[str, str]) -> None:
    assert (await wizard.post(accept, body)).status_code == 400

  async def test_does_not_reveal_or_accept_another_companys_job(self, wizard: Wizard, session: AsyncSession, user: User) -> None:
    other = Wizard(session, await make_company(session, user, active=False), user, wizard.nudges)
    assert (await wizard.post(accept, {"jobId": str(await other.job())})).status_code == 404
    assert (await other.jobs())[0]["state"] == "needs_attention"

  @pytest.mark.parametrize(("phase", "state"), [("import", "needs_attention"), ("link", "running"), ("discover", "retry_wait")])
  async def test_refuses_an_unfinished_job_whose_unprocessed_records_would_vanish(self, wizard: Wizard, phase: str, state: str) -> None:
    job = await wizard.job(phase=phase, state=state)
    assert error_of(await wizard.post(accept, {"jobId": str(job)})) == (409, "MIGRATION_NOT_ACCEPTABLE")
    with pytest.raises(RpcError, match="MIGRATION_NOT_ACCEPTABLE"):
      await migration_jobs.accept_provider_migration_job(wizard.session, job, wizard.id, wizard.user.id)

  async def test_finishes_a_reviewed_job_as_the_member_who_accepted_it_and_starts_no_worker(self, wizard: Wizard, user: User, nudged: list[str]) -> None:
    job = await wizard.job(error_code="MIGRATION_RETRY")
    chunk = await wizard.chunk(job)
    for _ in range(2):  # A repeated acceptance answers with the finished job.
      response = await wizard.post(accept, {"jobId": str(job)})
      assert (response.status_code, json_of(response)) == (200, {"data": {"jobId": str(job)}})
    [row] = await wizard.jobs()
    assert (row["state"], row["review_accepted_by"], row["error_code"]) == ("completed", user.id, None)
    assert row["review_accepted_at"] is not None
    assert nudged == []
    # The record keeps its state and reason, so the result goes on listing it.
    assert [issue["id"] for issue in (await wizard.status(job))["issues"]] == [str(chunk)]

  async def test_says_the_import_was_not_accepted_when_the_database_refuses(self, wizard: Wizard, monkeypatch: pytest.MonkeyPatch) -> None:
    job = await wizard.job()
    Fakes(monkeypatch).patch(service, "accept_provider_migration_job", RpcError("MIGRATION_NOT_ACCEPTABLE"))
    response = await wizard.post(accept, {"jobId": str(job)})
    assert error_of(response) == (409, "MIGRATION_ACCEPT_FAILED")
    assert "kunde inte godkännas" in json_of(response)["error"]["message"]
    facts = {"jobId": str(job), "failure": "MIGRATION_NOT_ACCEPTABLE", "pgCode": "P0001"}
    assert wizard.ctx.log.of("warn") == [("accept_provider_migration_job refused", facts)]


class TestTheReviewAFinishedImportStopsFor:
  async def test_reads_no_records_while_the_import_is_still_running(self, wizard: Wizard) -> None:
    job = await wizard.job(phase="import", state="running")
    await wizard.chunk(job)
    status = await wizard.status(job)
    assert status["issues"] == []
    assert status["review"] == {"total": 1, "acceptable": False, "truncated": False, "unchanged": False, "staleOutsideYears": 0}

  async def test_names_each_record_from_its_own_snapshot_and_says_whether_it_reached_fortknox(self, wizard: Wizard) -> None:
    job, invoice = await wizard.job(), uuid4()
    missing = "MIGRATION_SUPPLIER_INVOICE_NUMBER_MISSING"
    await wizard.chunk(job, "si-1", payload=seal_migration_payload(provider_dto("review_bokio_numberless"))["payload"], error_code=missing)
    link = {"invoiceNumber": "1003", "invoiceDate": "2026-03-02", "totalSek": 11200, "sourceVoucher": {"series": "K", "number": 5}}
    review = {"kind": "registration", "outcome": "amountMismatch", "bookedSek": 11240, "expectedSek": 11200}
    await wizard.chunk(
      job,
      "inv-1003",
      resource="salesInvoices",
      resource_order=5,
      error_code="MIGRATION_REGISTRATION_REVIEW",
      error_phase="link",
      target_id=invoice,
      receipt={"link": link, "review": review},
    )
    status = json_of(await read(make_request(URL, params={"jobId": str(job)}), wizard.ctx))["data"]
    first, second = status["issues"]
    assert first["label"] == {"number": None, "date": "2026-02-10", "amount": 450, "currency": "SEK", "party": "Leverantören AB"}
    assert (first["imported"], first["target_id"], first["repeated"], first["error_phase"]) == (False, None, False, "import")
    assert (first["voucher"], first["review"], first["error_code"]) == (None, None, missing)
    assert (second["imported"], second["target_id"], second["error_phase"]) == (True, str(invoice), "link")
    assert (second["voucher"], second["review"]) == ({"series": "K", "number": 5}, review)
    # An unreadable snapshot falls back to the receipt the import wrote.
    assert second["label"] == {"number": "1003", "date": "2026-03-02", "amount": 11200, "currency": "SEK", "party": None}
    assert status["review"] == {"total": 2, "acceptable": True, "truncated": False, "unchanged": False, "staleOutsideYears": 0}

  async def test_names_a_foreign_invoice_refused_for_its_missing_total_without_the_placeholder_0(self, wizard: Wizard) -> None:
    job = await wizard.job(provider="visma")
    payload = seal_migration_payload(provider_dto("review_visma_eur_without_total"))["payload"]
    await wizard.chunk(job, "eur-1", resource="salesInvoices", payload=payload, error_code="MIGRATION_CURRENCY_TOTAL_MISSING")
    [issue] = (await wizard.status(job))["issues"]
    assert issue["label"] == {"number": "2001", "date": "2026-03-10", "amount": None, "currency": "EUR", "party": "Kund AB"}

  async def test_names_a_customer_by_its_number_and_name(self, wizard: Wizard) -> None:
    job = await wizard.job()
    payload = seal_migration_payload({"id": "1", "customerNumber": "17", "party": {"name": "Kund AB"}})["payload"]
    await wizard.chunk(job, resource="customers", payload=payload)
    assert (await wizard.status(job))["issues"][0]["label"] == {"number": "17", "date": None, "amount": None, "currency": None, "party": "Kund AB"}

  async def test_a_retry_changed_nothing_once_every_record_failed_again_the_same_way(self, wizard: Wizard) -> None:
    job = await wizard.job()
    for source in ("a", "b"):
      await wizard.chunk(job, source, receipt={"previous_error_code": TAKEN})
    status = await wizard.status(job)
    assert all(issue["repeated"] for issue in status["issues"])
    assert status["review"]["unchanged"] is True

  async def test_keeps_the_retry_once_years_were_imported_after_invoices_were_declined(self, wizard: Wizard) -> None:
    """crm#2002."""
    job = await wizard.job()
    await wizard.chunk(job, "a", receipt={"previous_error_code": TAKEN})
    await wizard.chunk(job, "b", state="skipped", error_code=None, error_phase=None, receipt={"reason": "outsideFiscalYears"})
    await wizard.imported(imported_at=datetime.now(UTC) + timedelta(hours=1))
    review = (await wizard.status(job))["review"]
    assert review == {"total": 1, "acceptable": True, "truncated": False, "unchanged": False, "staleOutsideYears": 1}

  @pytest.mark.parametrize(
    ("previous", "current"), [("MIGRATION_INVOICE_AMBIGUOUS", TAKEN), ("MIGRATION_DETAIL_RETRY", "MIGRATION_DETAIL_RETRY"), (None, TAKEN)]
  )
  async def test_keeps_the_retry_when_a_record_failed_differently_or_for_a_passing_reason(self, wizard: Wizard, previous: str | None, current: str) -> None:
    job = await wizard.job()
    await wizard.chunk(job, error_code=current, receipt={"previous_error_code": previous} if previous else {})
    assert (await wizard.status(job))["review"]["unchanged"] is False


class TestAReviewLongerThanItsList:
  @pytest.fixture(autouse=True)
  def one_listed(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(migration_job_routes, "ISSUE_LIMIT", 1)

  async def review(self, wizard: Wizard, *codes: tuple[str, str | None]) -> dict[str, Any]:
    """The review of records with these (code, previous code), of which the first is listed."""
    job = await wizard.job()
    for order, (code, previous) in enumerate(codes):
      await wizard.chunk(job, str(order), resource_order=order, error_code=code, receipt={"previous_error_code": previous} if previous else {})
    status = await wizard.status(job)
    assert (len(status["issues"]), status["review"]["total"], status["review"]["truncated"]) == (1, len(codes), True)
    return status["review"]

  async def test_stops_offering_the_retry_once_every_record_failed_again_the_same_way(self, wizard: Wizard) -> None:
    assert (await self.review(wizard, (TAKEN, TAKEN), (TAKEN, TAKEN), ("23502", "23502")))["unchanged"] is True

  @pytest.mark.parametrize("unlisted", [(TAKEN, None), (TAKEN, "MIGRATION_INVOICE_AMBIGUOUS"), ("MIGRATION_DETAIL_RETRY", "MIGRATION_DETAIL_RETRY")])
  async def test_keeps_the_retry_when_an_unlisted_record_may_still_change(self, wizard: Wizard, unlisted: tuple[str, str | None]) -> None:
    assert (await self.review(wizard, (TAKEN, TAKEN), unlisted))["unchanged"] is False

  async def test_does_not_read_the_unlisted_records_when_a_listed_one_already_keeps_the_retry(self, wizard: Wizard, monkeypatch: pytest.MonkeyPatch) -> None:
    rest = Fakes(monkeypatch).patch(migration_job_routes, "_every_record_repeated", True)
    assert (await self.review(wizard, ("23502", None), (TAKEN, TAKEN)))["unchanged"] is False
    assert rest.calls == []


class TestProviderMigrationCounts:
  async def test_counts_each_register_by_what_became_of_its_records(self, wizard: Wizard, session: AsyncSession, user: User) -> None:
    job = await wizard.job()
    customer = await insert_row(session, "customers", company_id=wizard.id, user_id=user.id, name="Kund AB", customer_type="swedish_business")

    async def invoice(number: str, **values: Any) -> UUID:
      facts = {"customer_id": customer, "invoice_date": date(2026, 3, 1), "due_date": date(2026, 3, 31), "currency": "SEK", "vat_treatment": "standard_25"}
      return await insert_row(
        session,
        "invoices",
        company_id=wizard.id,
        user_id=user.id,
        invoice_number=number,
        status="sent",
        subtotal=1000,
        vat_amount=250,
        total=1250,
        **facts,
        **values,
      )

    original = await invoice("1038")
    paired = await invoice("1043", credited_invoice_id=original)
    unpaired, unlinked_yet, flagged = await invoice("1044"), await invoice("1045"), await invoice("1046")
    names_invoice = {"link": {"creditedInvoiceRef": {"id": "1038"}}}
    sales = {"resource": "salesInvoices", "error_code": None, "error_phase": None}
    await wizard.chunk(job, "1", state="done", target_id=paired, receipt=names_invoice, **sales)
    await wizard.chunk(job, "2", state="done", target_id=unpaired, receipt=names_invoice, **sales)
    # Before the link phase a referenced credit note is not unlinked, it is not yet paired.
    await wizard.chunk(job, "3", state="imported", target_id=unlinked_yet, receipt=names_invoice, **sales)
    await wizard.chunk(job, "4", state="planned", target_id=flagged, receipt={"warnings": {"creditNoteUnlinked": True, "fxUnresolved": True}}, **sales)
    await wizard.chunk(job, "5", state="pending", receipt={"warnings": {"vatUnresolved": True}}, **sales)
    await wizard.chunk(job, "6")
    counts = {row["resource"]: row for row in await migration_jobs.provider_migration_counts(session, job)}
    assert counts["salesInvoices"] == {
      "resource": "salesInvoices",
      "total": 5,
      "imported": 4,
      "completed": 2,
      "skipped": 0,
      "needs_attention": 0,
      "pending": 3,
      "fx_unresolved": 1,
      "vat_unresolved": 1,
      "credit_notes_unlinked": 2,
      "credit_notes_linked": 1,
      "outside_years_stale": 0,
    }
    assert (counts["supplierInvoices"]["total"], counts["supplierInvoices"]["needs_attention"]) == (1, 1)


async def test_the_nudge_is_a_job_sent_after_the_commit(monkeypatch: pytest.MonkeyPatch) -> None:
  import api.worker
  from api.migration_providers import jobs

  sent: list[tuple[str, ...]] = []
  monkeypatch.setattr(api.worker, "enqueue_job", lambda *args: sent.append(args))
  job = uuid4()
  service.run_provider_migration_worker_after_commit(job)
  assert sent == [("migration_providers.run_job", str(job))]
  assert dramatiq.get_broker().get_actor("migration_providers.run_job").fn.__name__ == jobs.run_job.__name__
