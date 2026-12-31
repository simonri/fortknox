"""Port of src/extensions/general/arcim-migration/lib/__tests__/migration-job-worker.test.ts, migration-job-worker-budget
.test.ts and migration-job-worker-parked.test.ts: the durable worker of a provider migration job.

The job, its chunks, the RPCs and the mappers are real, which the TS mocked; the provider is replaced. The TS advanced a fake
clock: here a step moves the worker's clock (`job.clock_ms`), or a shortened budget really runs out."""

import asyncio
import dataclasses
import json
import time
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, NoReturn
from uuid import UUID, uuid4

import httpx
import pytest
from api.common import fetch as fetch_module
from api.common.execution_budget import ExecutionBudgetExceeded
from api.customers.protect_personal_number import encrypt_customer_personal_number
from api.migration_providers import migration_job_worker as worker
from api.migration_providers.migration_job_worker import MigrationDeadlineError, invoice_party_source_id, pair_migrated_credit_notes
from api.migration_providers.provider_data_fetcher import HydratedInvoices, HydratedParties, fetch_migration_page
from api.migration_providers.provider_errors import BokioApiError, ConsentResolutionError, FortnoxApiError
from api.parties.rpc import RpcError
from api.tests.import_export.arcim import ProviderApiError, insert_row, insert_sie_import
from api.tests.import_export.migration_worker import MigrationJob, customer_dto, invoice_dto, line, page_of, sek, supplier_dto
from api.tests.import_export.provider_site import provider_site
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.asyncio


HUNG_REQUEST_RUN_MS = 2_000
"""Real time: with the short reserves, a loaded runner still claims the job and starts the request before it runs out."""


async def hang(*_args: Any, **_kwargs: Any) -> NoReturn:
  await asyncio.Event().wait()
  raise AssertionError("unreachable")


def short_reserves(monkeypatch: pytest.MonkeyPatch) -> None:
  """The run's reserves in tenths of a second, so a hung step really runs out."""
  monkeypatch.setattr(worker, "STEP_RESERVE_MS", 200)
  monkeypatch.setattr(worker, "WRITE_RESERVE_MS", 100)


def takes(job: MigrationJob, ms: float, answer: Any) -> Callable[..., Any]:
  """A provider step that takes `ms`, on the worker's clock."""

  def step(*_args: Any, **_kwargs: Any) -> Any:
    job.clock_ms += ms
    return answer

  return step


def without_detail(kind: type, *records: dict[str, Any], aborted_by: str | None = None, auth_error: Exception | None = None) -> Any:
  return kind(list(records), frozenset(r["id"] for r in records), {"abortedBy": aborted_by} if aborted_by else {}, auth_error)


class TestBoundedDurableWorker:
  @pytest.mark.parametrize("token", ["worker_id", "attempt"])
  async def test_stops_when_the_lease_changes_after_a_checkpoint(self, job: MigrationJob, token: str) -> None:
    await job.start()
    job.fakes.fetch_migration_page.answer = page_of(customer_dto("1"))
    real = job.real["save_provider_migration_page"]

    async def saved_then_taken(session: Any, *args: Any, **kwargs: Any) -> None:
      await real(session, *args, **kwargs)
      change = "worker_id = uuid_generate_v4()" if token == "worker_id" else "attempt = attempt + 1"
      await session.execute(text(f"UPDATE migration_jobs SET {change} WHERE id = CAST(:j AS uuid)"), {"j": job.id})

    job.instead["save_provider_migration_page"] = saved_then_taken
    await job.run()
    assert await job.chunks() == {"1": "pending"}
    assert await job.is_(state="running")
    assert job.order == ["claim_provider_migration_job", "save_provider_migration_page"]

  @pytest.mark.parametrize("resource", ["salesInvoices", "supplierInvoices"])
  async def test_isolates_an_invoice_with_inconsistent_vat_rows_before_writing_it(self, job: MigrationJob, resource: str) -> None:
    await job.start("visma", resource, phase="import")
    chunk = await job.chunk(resource, invoice_dto("invoice", lines=[line(100, taxAmount=sek(0))]))
    await job.run()
    assert job.committed == [{"id": chunk, "error": "MIGRATION_ROWS_MISMATCH"}]
    assert await job.is_(state="needs_attention")

  async def test_refuses_supplier_rows_the_mapper_found_off_their_invoice_vat_established_or_not(self, job: MigrationJob) -> None:
    await job.start("visma", "supplierInvoices", phase="import")
    dto = invoice_dto("invoice", lines=[line(60, taxPercent=None)], taxTotal=None)
    dto["legalMonetaryTotal"] = {"payableAmount": sek(125)}
    chunk = await job.chunk("supplierInvoices", dto)
    await job.run()
    assert job.committed == [{"id": chunk, "error": "MIGRATION_ROWS_MISMATCH"}]

  async def test_refuses_a_foreign_visma_invoice_without_a_total_in_its_own_currency_and_writes_nothing_for_it(
    self, job: MigrationJob, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await job.start("visma", "salesInvoices", phase="import")
    rates = job.fakes.patch(worker, "build_fx_rate_index", {})
    mapped = []
    monkeypatch.setattr(worker, "map_sales_invoice", lambda *args: mapped.append(args))
    chunk = await job.chunk("salesInvoices", invoice_dto("eur-1", currencyCode="EUR", totalUnresolved=True))
    await job.run()
    assert job.committed == [{"id": chunk, "error": "MIGRATION_CURRENCY_TOTAL_MISSING"}]
    assert mapped == []
    assert rates.calls == []
    assert "adopt_provider_migration_invoice_party" not in job.order
    assert await count(job, "customers") == 0
    assert await job.chunks() == {"eur-1": "needs_attention"}
    assert await job.is_(state="needs_attention")

  async def test_keeps_a_bokio_invoice_whose_rows_name_no_account_without_rows(self, job: MigrationJob) -> None:
    await job.start("bokio", "supplierInvoices", phase="import")
    job.fakes.patch(worker, "link_migrated_registration_vouchers", {"reports": []})
    chunk = await job.chunk("supplierInvoices", invoice_dto("si", lines=[line(100, accountNumber=None)], supplierEvidence={"itemsComplete": True}))
    await job.run()
    [record] = job.committed
    assert (record["id"], record["items"], "error" in record) == (chunk, [], False)

  async def test_refuses_another_providers_invoice_whose_rows_name_no_account_as_missing_lines(self, job: MigrationJob) -> None:
    await job.start("visma", "supplierInvoices", phase="import")
    chunk = await job.chunk("supplierInvoices", invoice_dto("si", lines=[line(100, accountNumber=None)]))
    await job.run()
    assert job.committed == [{"id": chunk, "error": "MIGRATION_SOURCE_LINES_MISSING"}]

  async def test_keeps_same_named_bokio_customers_and_suppliers_separate_through_their_source_references(self) -> None:
    for party in ("party-a", "party-b"):
      dto = invoice_dto("invoice", _raw={"customerRef": {"id": party, "name": "Same name"}, "supplierRef": {"id": party, "name": "Same name"}})
      assert invoice_party_source_id("bokio", "salesInvoices", dto) == party
      assert invoice_party_source_id("bokio", "supplierInvoices", dto) == party

  async def test_does_not_identify_unknown_invoice_parties_by_their_shared_name(self) -> None:
    first, second = invoice_dto("invoice-a", _raw={}), invoice_dto("invoice-b", _raw={})
    identity = invoice_party_source_id("bokio", "salesInvoices", first)
    # The digest Accounted stored: a rerun must find the mappings its imports left.
    assert identity == "invoice-party:ab2fda083c86916218c0244943e0d368fa6c3741f60b31e8b3dda12cb805bb8b"
    assert identity == invoice_party_source_id("bokio", "salesInvoices", first)
    assert identity != invoice_party_source_id("bokio", "salesInvoices", second)

  async def test_pauses_without_persisting_snapshots_when_the_encryption_key_is_missing(self, job: MigrationJob, monkeypatch: pytest.MonkeyPatch) -> None:
    await job.start()
    monkeypatch.delenv("PERSONNUMMER_ENCRYPTION_KEY")
    job.fakes.fetch_migration_page.answer = page_of(customer_dto("1"))
    await job.run()
    assert await job.is_(state="needs_attention", error_code="PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED")
    assert await job.chunks() == {}
    assert job.named("save_provider_migration_page") == []

  async def test_resumes_the_saved_page_after_a_rate_limit_and_commits_a_large_register_in_bounded_groups(self, job: MigrationJob) -> None:
    await job.start()
    page = job.fakes.fetch_migration_page
    page.once = [
      page_of(*(customer_dto(str(n)) for n in range(351)), next_page=2, total=352),
      ProviderApiError("rate limited", 429),
      page_of(customer_dto("351"), total=352),
    ]
    await job.run()
    assert await job.is_(state="retry_wait", next_page=2, error_code="PROVIDER_RATE_LIMITED")
    assert len(await job.chunks()) == 351
    await job.run()
    assert [args[4] for args in page.args] == [1, 2, 2]
    assert await job.is_(state="completed")
    assert list((await job.chunks()).values()) == ["done"] * 352
    commits = job.named("commit_provider_migration_records")
    assert len(commits) == 36
    assert max(len(records) for (records,) in commits) == 10
    assert [args[3] for args in job.named("save_provider_migration_page")] == [0, 2, None]

  async def test_keeps_prepared_healthy_records_when_the_next_invoice_loses_authorization(self, job: MigrationJob) -> None:
    await job.start("visma", "salesInvoices", phase="import")
    a, b = invoice_dto("a"), invoice_dto("b")
    for dto in (a, b):
      await job.chunk("salesInvoices", dto)
    hydrate = job.fakes.hydrate_sales_invoices
    hydrate.once = [HydratedInvoices([a]), without_detail(HydratedInvoices, b, aborted_by="auth")]
    await job.run()
    assert await job.chunks() == {"a": "imported", "b": "pending"}
    assert await job.is_(state="needs_attention", error_code="PROVIDER_AUTH_EXPIRED")
    assert all(len(args[3]) == 1 for args in hydrate.args)

  async def test_isolates_an_exhausted_detail_failure_while_continuing_healthy_invoices(self, job: MigrationJob) -> None:
    await job.start("visma", "salesInvoices", phase="import")
    for source in ("a", "b"):
      await job.chunk("salesInvoices", invoice_dto(source))
    job.fakes.hydrate_sales_invoices.once = [without_detail(HydratedInvoices, invoice_dto("a"), aborted_by="budget")]
    await job.run()
    assert await job.chunks() == {"a": "needs_attention", "b": "done"}
    assert await job.is_(state="needs_attention")

  async def test_resumes_a_healthy_detail_when_only_the_invocation_time_runs_out(self, job: MigrationJob) -> None:
    await job.start("visma", "salesInvoices", phase="import")
    a, b = invoice_dto("a"), invoice_dto("b")
    for dto in (a, b):
      await job.chunk("salesInvoices", dto)
    hydrate = job.fakes.hydrate_sales_invoices
    hydrate.once = [takes(job, 3000, HydratedInvoices([a])), takes(job, 2000, without_detail(HydratedInvoices, b, aborted_by="budget"))]
    await job.run(15_000)
    assert 1000 < hydrate.args[1][4] <= 2000
    assert await job.chunks() == {"a": "imported", "b": "pending"}
    assert await job.is_(state="queued")
    assert job.releases == [(None, 0)]
    job.clock_ms = 0
    await job.run()
    assert await job.is_(state="completed")

  async def test_yields_a_hung_provider_request_at_the_worker_deadline_without_advancing_its_cursor_as_a_stall(
    self, job: MigrationJob, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    short_reserves(monkeypatch)
    await job.start()
    job.fakes.fetch_migration_page.answer = hang
    await job.run(HUNG_REQUEST_RUN_MS)
    assert await job.is_(state="retry_wait", error_code="MIGRATION_STALLED", failures=1, next_page=1)
    assert await job.chunks() == {}

  async def test_names_the_step_and_the_error_class_when_a_register_page_times_out(self, job: MigrationJob) -> None:
    await job.start("visma", "customers", "supplierInvoices", resource_index=2, next_page=4)
    job.fakes.fetch_migration_page.answer = TimeoutError("The operation was aborted due to timeout")
    await job.run()
    assert await job.is_(state="retry_wait", error_code="PROVIDER_TIMEOUT", next_page=4, failures=1)
    [yielded] = job.logged("migration yielded")
    expected = {"code": "PROVIDER_TIMEOUT", "needsAttention": False, "phase": "discover", "resource": "supplierInvoices", "page": 4}
    assert expected.items() <= yielded.items()
    assert yielded["errorName"] == "TimeoutError"
    assert isinstance(yielded["elapsedMs"], int)

  @pytest.mark.parametrize(
    ("failure", "code"),
    [
      pytest.param(TimeoutError("The operation was aborted due to timeout"), "PROVIDER_TIMEOUT", id="a register page that timed out"),
      pytest.param(RuntimeError("boom"), "MIGRATION_RETRY", id="a failure with no class"),
    ],
  )
  async def test_retries_with_the_same_backoff_and_parks_it_after_five_in_a_row(self, job: MigrationJob, failure: Exception, code: str) -> None:
    await job.start(next_page=4)
    job.fakes.fetch_migration_page.answer = failure
    for claim in range(1, 5):
      await job.run()
      assert await job.is_(state="retry_wait", error_code=code, failures=claim, next_page=4)
    await job.run()
    assert await job.is_(state="needs_attention", error_code=code, failures=5, next_page=4)
    assert [seconds for _, seconds in job.releases] == [15, 30, 60, 120, -1]

  async def test_treats_its_own_exhausted_budget_as_a_deferral_after_a_saved_page_even_on_a_long_failure_streak(self, job: MigrationJob) -> None:
    await job.start(failures=4, next_page=4)
    page = job.fakes.fetch_migration_page
    page.once, page.answer = [page_of(customer_dto("1"), next_page=5, total=2)], ExecutionBudgetExceeded("migration-list")
    await job.run()
    assert await job.is_(state="queued", error_code=None, failures=0, next_page=5)
    [yielded] = job.logged("migration yielded")
    assert (yielded["code"], yielded["needsAttention"], yielded["errorName"]) == ("MIGRATION_DEADLINE", False, "ExecutionBudgetExceeded")

  async def test_counts_a_claim_that_ran_out_of_time_with_nothing_saved_as_a_stall_and_parks_the_job_after_five_in_a_row(self, job: MigrationJob) -> None:
    await job.start(next_page=4)
    job.fakes.fetch_migration_page.answer = ExecutionBudgetExceeded("migration-list")
    for claim in range(1, 5):
      await job.run()
      assert await job.is_(state="retry_wait", error_code="MIGRATION_STALLED", failures=claim, next_page=4)
    assert job.releases[-1] == ("MIGRATION_STALLED", 120)
    assert job.logged("migration yielded", "error") == []
    await job.run()
    assert await job.is_(state="needs_attention", error_code="MIGRATION_STALLED", failures=5, next_page=4)
    [parked] = job.logged("migration yielded", "error")
    assert {"code": "MIGRATION_STALLED", "needsAttention": True, "phase": "discover", "page": 4}.items() <= parked.items()

  async def test_reports_a_claim_whose_time_ran_out_before_the_first_step_as_a_stall(self, job: MigrationJob) -> None:
    await job.start()
    job.fakes.resolve_consent.once = [takes(job, 15_000, job.fakes.resolve_consent.answer)]
    await job.run(20_000)
    assert job.fakes.fetch_migration_page.calls == []
    assert await job.is_(state="retry_wait", error_code="MIGRATION_STALLED", failures=1)

  async def test_logs_a_database_failure_by_its_code_and_keeps_the_message_out(self, job: MigrationJob) -> None:
    await job.start()
    job.fakes.fetch_migration_page.answer = page_of(customer_dto("1"))

    async def refused(*_args: Any) -> NoReturn:
      raise RpcError("duplicate key: customer Example AB, balance 12345.67", "23505")

    job.instead["save_provider_migration_page"] = refused
    await job.run()
    assert await job.is_(state="retry_wait", error_code="MIGRATION_RETRY")
    [yielded] = job.logged("migration yielded")
    assert (yielded["errorName"], yielded["dbCode"], yielded["page"]) == ("RpcError", "23505", 1)
    assert not any(word in json.dumps(yielded, default=str) for word in ("Example AB", "12345", "duplicate"))

  async def test_measures_the_failed_step_without_the_release_that_follows_it(self, job: MigrationJob) -> None:
    await job.start()
    job.fakes.fetch_migration_page.answer = TimeoutError("timeout")
    release = job.real["release_provider_migration_job"]

    async def slow(*args: Any, **kwargs: Any) -> None:
      job.clock_ms += 3000
      await release(*args, **kwargs)

    job.instead["release_provider_migration_job"] = slow
    await job.run()
    assert await job.is_(state="retry_wait")
    assert job.logged("migration yielded")[0]["elapsedMs"] < 1000

  async def test_bounds_reads_as_well_as_provider_operations(self) -> None:
    with pytest.raises(MigrationDeadlineError):
      await worker.within_migration_deadline(hang(), time.time() * 1000 + 25)

  @pytest.mark.parametrize("phase", ["claim", "read", "commit", "release"])
  async def test_returns_within_budget_when_the_database_hangs(self, job: MigrationJob, monkeypatch: pytest.MonkeyPatch, phase: str) -> None:
    short_reserves(monkeypatch)
    await job.start(phase="import" if phase == "read" else "discover")
    job.fakes.fetch_migration_page.answer = RuntimeError("provider unavailable") if phase == "release" else page_of(customer_dto("1"))
    hung = {"claim": "claim_provider_migration_job", "commit": "save_provider_migration_page", "release": "release_provider_migration_job"}
    if phase == "read":
      execute = job.worker_session.execute

      async def hang_on_chunks(statement: Any, *args: Any, **kwargs: Any) -> Any:
        return await (hang() if "FROM migration_job_chunks" in str(statement) and "payload" in str(statement) else execute(statement, *args, **kwargs))

      monkeypatch.setattr(job.worker_session, "execute", hang_on_chunks)
    else:
      job.instead[hung[phase]] = hang
    started = time.monotonic()
    await asyncio.wait_for(job.run(600), 5)
    assert time.monotonic() - started < 2

  async def test_does_not_start_a_late_write_after_a_timed_out_follow_up_finishes(self, job: MigrationJob) -> None:
    started = []

    async def write() -> None:
      started.append(True)

    with pytest.raises(MigrationDeadlineError):
      await worker._call(job.worker_session, write, time.time() * 1000 - 1)
    assert started == []

  async def test_cancels_a_stalled_step_at_the_deadline(self, job: MigrationJob) -> None:
    """The TS aborted the PostgREST request; here the step is cancelled and the session still works."""
    cancelled = []

    async def stalled() -> None:
      try:
        await hang()
      finally:
        cancelled.append(True)

    with pytest.raises(MigrationDeadlineError):
      await worker._step(job.worker_session, stalled(), time.time() * 1000 + 100)
    assert cancelled == [True]
    assert (await job.worker_session.execute(text("SELECT 1"))).scalar_one() == 1

  async def test_isolates_a_2001_line_invoice_and_keeps_the_next_healthy_invoice(self, job: MigrationJob) -> None:
    await job.start("visma", "salesInvoices", phase="import")
    huge = await job.chunk("salesInvoices", invoice_dto("huge", lines=[line(0.1)] * 2001))
    await job.chunk("salesInvoices", invoice_dto("healthy", net=300, vat=75, lines=[line()] * 3))
    await job.run()
    assert await job.chunks() == {"huge": "needs_attention", "healthy": "done"}
    assert {"id": huge, "error": "MIGRATION_INVOICE_TOO_LARGE"} in job.committed


async def count(job: MigrationJob, table: str) -> int:
  return (await job.session.execute(text(f"SELECT count(*) FROM {table} WHERE company_id = :c"), {"c": job.company_id})).scalar_one()


async def test_pauses_before_any_source_fetch_if_reconnecting_changed_the_provider_account(job: MigrationJob) -> None:
  await job.start()
  job.connect("5569999999")
  await job.run()
  assert await job.is_(state="needs_attention", error_code="MIGRATION_SOURCE_IDENTITY_CHANGED")
  assert job.fakes.fetch_migration_page.calls == []


async def test_recognizes_the_consent_resolvers_structured_authorization_errors(job: MigrationJob) -> None:
  await job.start()
  job.fakes.resolve_consent.answer = ConsentResolutionError(401, "No tokens found")
  await job.run()
  assert await job.is_(state="needs_attention", error_code="PROVIDER_AUTH_EXPIRED")
  assert job.fakes.fetch_migration_page.calls == []
  [yielded] = job.logged("migration yielded")
  assert {"code": "PROVIDER_AUTH_EXPIRED", "needsAttention": True, "httpStatus": 401}.items() <= yielded.items()


PARTY = {"customers": customer_dto, "suppliers": supplier_dto}


class TestFortnoxPartiesTakeTheirDetailForm:
  """Customers their terms (crm#1245), suppliers their country and VAT number (crm#1436)."""

  @pytest.mark.parametrize("resource", ["customers", "suppliers"])
  async def test_imports_a_listed_party_from_its_detail_form(self, job: MigrationJob, resource: str) -> None:
    await job.start("fortnox", resource, phase="import")
    listed = PARTY[resource]("1001")
    await job.chunk(resource, listed)
    hydrate = getattr(job.fakes, f"hydrate_{resource}")
    detail = {**listed, "party": {"name": "Detailed 1001"}, "defaultPaymentTermsDays": 10, "vatNumber": "DE123456789"}
    hydrate.once = [HydratedParties([detail])]
    await job.run()
    assert [args[:4] for args in hydrate.args] == [("fortnox", "token", None, [listed])]
    [record] = job.committed
    assert (record["row"]["name"], record["row"]["vat_number"]) == ("Detailed 1001", "DE123456789")
    assert await job.chunks() == {"1001": "done"}

  @pytest.mark.parametrize("resource", ["customers", "suppliers"])
  async def test_skips_a_party_its_detail_form_names_inactive_which_the_list_cannot_say(self, job: MigrationJob, resource: str) -> None:
    await job.start("fortnox", resource, phase="import")
    listed = PARTY[resource]("1001")
    chunk = await job.chunk(resource, listed)
    getattr(job.fakes, f"hydrate_{resource}").once = [HydratedParties([{**listed, "active": False}])]
    await job.run()
    assert job.committed == [{"id": chunk, "skip": "inactive"}]

  @pytest.mark.parametrize("resource", ["customers", "suppliers"])
  async def test_never_saves_a_party_from_its_list_form_one_whose_detail_cannot_be_read_is_retried(self, job: MigrationJob, resource: str) -> None:
    await job.start("fortnox", resource, phase="import")
    listed = PARTY[resource]("1001")
    chunk = await job.chunk(resource, listed)
    getattr(job.fakes, f"hydrate_{resource}").once = [without_detail(HydratedParties, listed)]
    await job.run()
    assert job.committed == [{"id": chunk, "error": "MIGRATION_DETAIL_RETRY"}]
    assert await job.chunks() == {"1001": "needs_attention"}

  @pytest.mark.parametrize("resource", ["customers", "suppliers"])
  async def test_leaves_the_party_pending_when_only_the_invocation_time_runs_out(self, job: MigrationJob, resource: str) -> None:
    await job.start("fortnox", resource, phase="import")
    listed = PARTY[resource]("1001")
    await job.chunk(resource, listed)
    hydrate = getattr(job.fakes, f"hydrate_{resource}")
    hydrate.once = [without_detail(HydratedParties, listed, aborted_by="budget")]
    await job.run(15_000)
    assert hydrate.args[0][4] < 15_000
    assert job.committed == []
    assert await job.chunks() == {"1001": "pending"}
    assert await job.is_(state="retry_wait", error_code="MIGRATION_STALLED")

  async def test_skips_an_inactive_supplier_without_asking_for_its_detail(self, job: MigrationJob) -> None:
    await job.start("fortnox", "suppliers", phase="import")
    chunk = await job.chunk("suppliers", supplier_dto("7", active=False))
    await job.run()
    assert job.fakes.hydrate_suppliers.calls == []
    assert job.committed == [{"id": chunk, "skip": "inactive"}]


class TestTheCustomerNumberAndASuppliersDefaultAccountReachTheRow:
  """crm#1744"""

  async def chart(self, job: MigrationJob, account: str, *, active: bool) -> None:
    await job.session.execute(
      text("DELETE FROM chart_of_accounts WHERE company_id = :c AND account_number = ANY(ARRAY['5410', '6110'])"), {"c": job.company_id}
    )
    await insert_row(
      job.session,
      "chart_of_accounts",
      company_id=job.company_id,
      user_id=job.user.id,
      account_number=account,
      account_name="Konto",
      account_class=int(account[0]),
      account_group=account[:2],
      account_type="expense",
      normal_balance="debit",
      is_active=active,
    )

  async def test_maps_a_customer_with_the_provider_it_came_from_which_says_where_its_number_is(self, job: MigrationJob) -> None:
    await job.start("fortnox", "customers", phase="import")
    await job.chunk("customers", customer_dto("1001"))
    await job.run()
    assert job.committed[0]["row"]["customer_number"] == "1001"
    assert await job.chunks() == {"1001": "done"}

  async def test_hands_the_mapper_the_proposed_account_when_the_chart_holds_it_active(self, job: MigrationJob) -> None:
    await job.start("fortnox", "suppliers", phase="import")
    await self.chart(job, "5410", active=True)
    await job.chunk("suppliers", supplier_dto("7", defaultExpenseAccount="5410"))
    await job.run()
    assert job.committed[0]["row"]["default_expense_account"] == "5410"
    assert await job.chunks() == {"7": "done"}

  async def test_hands_it_no_account_the_chart_lacks_or_holds_inactive_and_the_supplier_still_imports(self, job: MigrationJob) -> None:
    await job.start("fortnox", "suppliers", phase="import")
    await self.chart(job, "5410", active=False)
    for number, account in (("7", "5410"), ("8", "6110")):
      await job.chunk("suppliers", supplier_dto(number, defaultExpenseAccount=account))
    await job.run()
    assert [record["row"]["default_expense_account"] for record in job.committed] == [None, None]
    assert await job.chunks() == {"7": "done", "8": "done"}

  async def test_reads_the_chart_once_per_account_in_a_batch_and_not_at_all_for_a_supplier_that_proposes_none(self, job: MigrationJob) -> None:
    await job.start("fortnox", "suppliers", phase="import")
    reads = job.fakes.patch(worker, "find_missing_active_accounts", [])
    for number in ("7", "8"):
      await job.chunk("suppliers", supplier_dto(number, defaultExpenseAccount="5410"))
    await job.chunk("suppliers", supplier_dto("9"))
    await job.run()
    assert [args[1] for args in reads.args] == [["5410"]]
    assert [record["row"]["default_expense_account"] for record in job.committed] == ["5410", "5410", None]


class TestARegisterRecordCommittedOntoAnExistingCardFillsWhatTheCardLacks:
  """crm#1436"""

  async def onto_card(self, job: MigrationJob, resource: str, record: dict[str, Any], **card: Any) -> UUID:
    """A pending record whose source already maps to a card of the company's."""
    await job.start("fortnox", resource, phase="import")
    kind = {"customer_type": "swedish_business"} if resource == "customers" else {"supplier_type": "swedish_business"}
    target = await insert_row(job.session, resource, company_id=job.company_id, user_id=job.user.id, name="Kund AB", **kind, **card)
    facts = {"provider": "fortnox", "account_key": "5560000000", "resource": resource, "source_id": "1001", "target_id": target}
    await insert_row(job.session, "migration_source_records", company_id=job.company_id, user_id=job.user.id, **facts)
    await job.chunk(resource, PARTY[resource]("1001", **record))
    await job.run()
    assert await job.chunks() == {"1001": "done"}
    assert await job.chunks("target_id") == {"1001": target}
    return target

  async def card(self, job: MigrationJob, table: str, target: UUID) -> Any:
    return (await job.session.execute(text(f"SELECT * FROM {table} WHERE id = :id"), {"id": target})).one()

  PHONE = {"party": {"name": "Kund AB", "contact": {"telephone": "08-123 45 67"}}}

  async def test_fills_the_phone_of_the_invoice_stub_the_customer_record_lands_on(self, job: MigrationJob) -> None:
    target = await self.onto_card(job, "customers", self.PHONE)
    assert (await self.card(job, "customers", target)).phone == "08-123 45 67"
    [filled] = job.logged("matched cards filled from the register", "info")
    assert (filled["filled"], filled["changed"]) == (1, 0)

  async def test_never_replaces_a_phone_the_card_already_has(self, job: MigrationJob) -> None:
    target = await self.onto_card(job, "customers", self.PHONE, phone="070-999 99 99")
    assert (await self.card(job, "customers", target)).phone == "070-999 99 99"

  async def test_fills_a_supplier_card_the_same_way(self, job: MigrationJob) -> None:
    target = await self.onto_card(job, "suppliers", self.PHONE)
    assert (await self.card(job, "suppliers", target)).phone == "08-123 45 67"

  @pytest.mark.parametrize(("held", "kept"), [(None, "1001"), ("K-7", "K-7")])
  async def test_fills_the_customer_number_of_a_card_that_has_none_and_never_replaces_one(self, job: MigrationJob, held: str | None, kept: str) -> None:
    target = await self.onto_card(job, "customers", self.PHONE, customer_number=held)
    card = await self.card(job, "customers", target)
    assert (card.customer_number, card.phone) == (kept, "08-123 45 67")

  async def test_fills_the_default_account_of_a_supplier_card_that_has_none_with_the_one_the_row_vetted(self, job: MigrationJob) -> None:
    job.fakes.patch(worker, "find_missing_active_accounts", [])
    target = await self.onto_card(job, "suppliers", {**self.PHONE, "defaultExpenseAccount": "5410"})
    card = await self.card(job, "suppliers", target)
    assert (card.default_expense_account, card.phone) == ("5410", "08-123 45 67")

  async def test_keeps_the_committed_import_when_the_fill_fails_and_logs_no_customer_data(self, job: MigrationJob) -> None:
    job.fakes.patch(worker, "write_customer_enrichment", RpcError("check violated: Kund AB 08-123 45 67", "23514"))
    target = await self.onto_card(job, "customers", self.PHONE)
    assert (await self.card(job, "customers", target)).phone is None
    assert await job.is_(state="completed")
    [warned] = job.logged("matched cards left without the register details")
    assert (warned["jobId"], warned["filled"], warned["dbCode"]) == (job.id, 0, "23514")
    assert not any(word in json.dumps(warned, default=str) for word in ("Kund AB", "08-123", "check violated"))


def fortnox_error(status: int, code: int, message: str) -> FortnoxApiError:
  return FortnoxApiError(f"Fortnox API error: {status}", status, json.dumps({"ErrorInformation": {"error": 1, "message": message, "code": code}}))


def supplier_register_forbidden() -> FortnoxApiError:
  # The live answer spells its keys with capitals.
  body = '{"ErrorInformation":{"Error":1,"Message":"Saknar behörighet för leverantörsregister.","Code":2003275}}'
  return FortnoxApiError("Fortnox API error: 403", 403, body)


REFUSED = "migration register refused by the provider: skipped"


class TestARegisterTheProviderRefuses:
  """A register Fortnox refuses (PH 149, PH 145). Its answer never changes on a retry: 2001101 (HTTP 400) when the company's
  plan lacks the module, a 403 or 2000663 when the user who connected lacks the right."""

  async def test_is_fetched_once_recorded_with_a_missing_licence_and_the_other_registers_import_and_complete_the_job(self, job: MigrationJob) -> None:
    await job.start("fortnox", "customers", "suppliers", "salesInvoices", "supplierInvoices")
    page = job.fakes.fetch_migration_page
    unlicensed = fortnox_error(400, 2001101, "Det finns ingen aktiv licens för önskat scope.")
    page.once = [unlicensed, page_of(supplier_dto("supplier-1")), unlicensed, page_of()]
    await job.run()
    assert [args[3:5] for args in page.args] == [("customers", 1), ("suppliers", 1), ("salesInvoices", 1), ("supplierInvoices", 1)]
    assert job.named("skip_provider_migration_resource") == [("customers", 1, "license"), ("salesInvoices", 1, "license")]
    assert job.releases == []
    assert await job.is_(state="completed", failures=0, error_code=None, refused_resources={"customers": "license", "salesInvoices": "license"})
    assert await job.chunks() == {"supplier-1": "done"}
    expected = {"jobId": job.id, "resource": "customers", "page": 1, "reason": "license", "errorName": "FortnoxApiError"}
    assert (expected | {"httpStatus": 400, "providerCode": "2001101"}).items() <= job.logged(REFUSED)[0].items()

  async def test_records_a_per_register_403_as_a_missing_permission_and_keeps_what_was_already_fetched(self, job: MigrationJob) -> None:
    await job.start("fortnox", "customers", "suppliers")
    page = job.fakes.fetch_migration_page
    page.once = [page_of(customer_dto("customer-1")), supplier_register_forbidden()]
    await job.run()
    assert len(page.calls) == 2
    assert await job.is_(state="completed", refused_resources={"suppliers": "permission"})
    assert await job.chunks() == {"customer-1": "done"}
    [refused] = job.logged(REFUSED)
    assert {"resource": "suppliers", "reason": "permission", "httpStatus": 403, "providerCode": "2003275"}.items() <= refused.items()

  async def test_records_a_user_right_refusal_fortnox_answers_with_http_400_as_a_missing_permission_not_as_a_retry(self, job: MigrationJob) -> None:
    """crm#1014: a Fortnox user restricted so only the accounting firm sees supplier invoices."""
    await job.start("fortnox", "customers", "suppliers", "supplierInvoices")
    page = job.fakes.fetch_migration_page
    page.once = [
      fortnox_error(400, 2001538, "Saknar behörighet för kundregister."),
      supplier_register_forbidden(),
      fortnox_error(400, 2002182, "Saknar behörighet för leverantörsfaktura."),
    ]
    await job.run()
    assert len(page.calls) == 3
    refused = dict.fromkeys(("customers", "suppliers", "supplierInvoices"), "permission")
    assert await job.is_(state="completed", error_code=None, refused_resources=refused)
    expected = {"resource": "supplierInvoices", "reason": "permission", "httpStatus": 400, "providerCode": "2002182"}
    assert expected.items() <= job.logged(REFUSED)[2].items()
    assert job.logged("migration yielded") == []

  async def test_still_parks_the_job_at_once_when_the_whole_api_licence_is_missing_without_skipping_anything(self, job: MigrationJob) -> None:
    await job.start("fortnox", "customers", "suppliers")
    page = job.fakes.fetch_migration_page
    page.once = [fortnox_error(400, 2001103, "Api-licens saknas.")]
    await job.run()
    assert len(page.calls) == 1
    assert job.named("skip_provider_migration_resource") == []
    assert await job.is_(state="needs_attention", error_code="PROVIDER_LICENSE_MISSING", resource_index=1)
    expected = {"code": "PROVIDER_LICENSE_MISSING", "needsAttention": True, "httpStatus": 400, "providerCode": "2001103"}
    assert expected.items() <= job.logged("migration yielded")[0].items()

  async def test_leaves_a_transient_provider_failure_on_the_retry_path(self, job: MigrationJob) -> None:
    await job.start("fortnox", "customers", "suppliers")
    job.fakes.fetch_migration_page.once = [FortnoxApiError("Fortnox API error: 503", 503, "")]
    await job.run()
    assert job.named("skip_provider_migration_resource") == []
    assert await job.is_(state="retry_wait", error_code="PROVIDER_UPSTREAM_ERROR", failures=1, resource_index=1)


def forbidden() -> BokioApiError:
  return BokioApiError("Bokio API error: 403 Forbidden", 403, '{"code":"forbidden"}')


class TestA403OnATokenThatStillWorks:
  """crm#1081: a Bokio integration token answers 403 for anything outside the read permissions it was created with, the status
  a dead grant can give too. The worker asks the token itself (company information) before it calls a 403 a dead grant."""

  async def importing(self, job: MigrationJob, *sources: str) -> None:
    await job.start("bokio", "salesInvoices", phase="import")
    job.connect(providerCompanyId="bokio-company")
    for source in sources:
      await job.chunk("salesInvoices", invoice_dto(source))

  async def test_stops_the_import_on_the_refused_detail_as_a_missing_permission_not_an_expired_connection(self, job: MigrationJob) -> None:
    await self.importing(job, "a", "b")
    refused = without_detail(HydratedInvoices, invoice_dto("b"), aborted_by="auth", auth_error=forbidden())
    job.fakes.hydrate_sales_invoices.once = [HydratedInvoices([invoice_dto("a")]), refused]
    probe = job.fakes.fetch_company_info_direct
    probe.answer = {"name": "Company"}
    await job.run()
    assert probe.args == [("bokio", "token", "bokio-company")]
    assert await job.chunks() == {"a": "imported", "b": "pending"}
    assert await job.is_(state="needs_attention", error_code="PROVIDER_RESOURCE_FORBIDDEN")
    expected = {"code": "PROVIDER_RESOURCE_FORBIDDEN", "needsAttention": True, "httpStatus": 403}
    assert expected.items() <= job.logged("migration yielded")[0].items()

  async def test_keeps_an_expired_connection_when_the_token_no_longer_answers_either(self, job: MigrationJob) -> None:
    await self.importing(job, "a")
    job.fakes.hydrate_sales_invoices.once = [without_detail(HydratedInvoices, invoice_dto("a"), aborted_by="auth", auth_error=forbidden())]
    job.fakes.fetch_company_info_direct.answer = BokioApiError("Bokio API error: 401 Unauthorized", 401)
    await job.run()
    assert len(job.fakes.fetch_company_info_direct.calls) == 1
    assert await job.is_(state="needs_attention", error_code="PROVIDER_AUTH_EXPIRED")

  async def test_never_probes_a_401_that_is_the_dead_token_itself(self, job: MigrationJob) -> None:
    await self.importing(job, "a")
    dead = BokioApiError("Bokio API error: 401 Unauthorized", 401)
    job.fakes.hydrate_sales_invoices.once = [without_detail(HydratedInvoices, invoice_dto("a"), aborted_by="auth", auth_error=dead)]
    await job.run()
    assert job.fakes.fetch_company_info_direct.calls == []
    assert await job.is_(state="needs_attention", error_code="PROVIDER_AUTH_EXPIRED")
    assert job.logged("migration yielded")[0]["httpStatus"] == 401

  async def test_skips_a_register_the_token_may_not_list_and_imports_the_rest_for_any_provider(self, job: MigrationJob) -> None:
    await job.start("bokio", "customers", "supplierInvoices")
    page = job.fakes.fetch_migration_page
    page.once = [page_of(customer_dto("customer-1")), forbidden()]
    job.fakes.fetch_company_info_direct.answer = {"name": "Company"}
    await job.run()
    assert len(page.calls) == 2
    assert await job.is_(state="completed", refused_resources={"supplierInvoices": "permission"})
    assert await job.chunks() == {"customer-1": "done"}

  async def test_parks_the_job_when_the_bokio_plan_has_no_api_access_reconnecting_cannot_change_it(self, job: MigrationJob) -> None:
    await job.start("bokio", "customers", "suppliers")
    page = job.fakes.fetch_migration_page
    page.once = [BokioApiError("Bokio API error: 403 Forbidden", 403, '{"error":"price_plan_feature_required"}')]
    await job.run()
    assert len(page.calls) == 1
    assert await job.is_(state="needs_attention", error_code="BOKIO_PLAN_NO_API")

  async def test_parks_the_job_as_an_expired_connection_when_the_probe_cannot_vouch_for_the_token(self, job: MigrationJob) -> None:
    await job.start("bokio", "customers", "suppliers")
    job.fakes.fetch_migration_page.once = [forbidden()]
    # No provider company id to ask with: no proof either way.
    job.fakes.fetch_company_info_direct.answer = None
    await job.run()
    assert job.named("skip_provider_migration_resource") == []
    assert await job.is_(state="needs_attention", error_code="PROVIDER_AUTH_EXPIRED", resource_index=1)


class TestPaidFortnoxSupplierInvoicesOnRequest:
  """crm#1114"""

  @pytest.mark.parametrize("asked", [True, False])
  async def test_lists_the_whole_register_only_for_a_job_whose_scope_asks_for_it(self, job: MigrationJob, asked: bool) -> None:
    scope = {"start": "2025-01-01", "end": "2025-12-31", **({"allSupplierInvoices": True} if asked else {})}
    await job.start("fortnox", "supplierInvoices", fiscal_year_scope=scope)
    page = job.fakes.fetch_migration_page
    page.answer = page_of()
    await job.run()
    assert [(args[3], kwargs) for args, kwargs in page.calls] == [("supplierInvoices", {"all_supplier_invoices": asked})]

  async def test_skips_an_invoice_cancelled_in_fortnox_without_fetching_its_detail(self, job: MigrationJob) -> None:
    scope = {"start": "2025-01-01", "end": "2025-12-31", "allSupplierInvoices": True}
    await job.start("fortnox", "supplierInvoices", phase="import", fiscal_year_scope=scope)
    chunk = await job.chunk("supplierInvoices", invoice_dto("7", status="cancelled", issueDate="2025-03-01"))
    await job.run()
    assert job.fakes.hydrate_supplier_invoices.calls == []
    assert job.committed == [{"id": chunk, "skip": "cancelled"}]


class TestTheFiscalYearsAnInvoiceIsJudgedBy:
  """crm#2002: a job created after the first fiscal years of a migration were imported declined the invoices of the years
  imported next. An invoice is judged by the years imported when it is processed."""

  FIRST_RUN = {"start": "2017-05-01", "end": "2023-04-30"}

  async def seed(self, job: MigrationJob, issued: str, *years: tuple[str, str | None], **other: Any) -> str:
    await job.start("visma", "salesInvoices", phase="import", fiscal_year_scope=self.FIRST_RUN)
    for start, end in years:
      await self.year(job, start, end)
    return await job.chunk("salesInvoices", invoice_dto(f"inv-{issued}", issueDate=issued, dueDate=issued))

  async def year(self, job: MigrationJob, start: str, end: str | None, company: UUID | None = None, status: str = "completed") -> None:
    ends = date.fromisoformat(end) if end else None
    await insert_sie_import(
      job.session, company or job.company_id, job.user.id, status=status, fiscal_year_start=date.fromisoformat(start), fiscal_year_end=ends
    )

  async def test_imports_an_invoice_of_a_year_imported_after_the_job_was_created(self, job: MigrationJob) -> None:
    years = [("2017-05-01", "2018-04-30"), ("2022-05-01", "2023-04-30"), ("2025-05-01", "2026-04-30")]
    chunk = await self.seed(job, "2025-09-14", *years)
    await job.run()
    assert len(job.fakes.hydrate_sales_invoices.calls) == 1
    [record] = job.committed
    assert record["id"] == chunk
    assert record["row"]["invoice_date"] == "2025-09-14"

  async def test_still_declines_an_invoice_issued_after_the_last_year_imported_now_without_fetching_its_detail(self, job: MigrationJob) -> None:
    chunk = await self.seed(job, "2026-05-02", ("2017-05-01", "2018-04-30"), ("2025-05-01", "2026-04-30"))
    await job.run()
    assert job.fakes.hydrate_sales_invoices.calls == []
    assert job.committed == [{"id": chunk, "skip": "outsideFiscalYears"}]

  async def test_reads_the_companys_imports_in_place_and_only_those(self, job: MigrationJob) -> None:
    # Another company's year, and a year whose import failed, widen nothing.
    chunk = await self.seed(job, "2025-09-14", ("2017-05-01", "2023-04-30"))
    await self.year(job, "2025-05-01", "2026-04-30", company=await make_company(job.session, job.user, name="Other AB", active=False))
    await self.year(job, "2025-05-01", "2026-04-30", status="failed")
    await job.run()
    assert job.committed == [{"id": chunk, "skip": "outsideFiscalYears"}]

  async def test_falls_back_to_the_years_stored_on_the_job_when_no_import_has_bounds_to_read(self, job: MigrationJob) -> None:
    chunk = await self.seed(job, "2025-09-14", ("2017-05-01", "2023-04-30"), ("2025-05-01", None))
    await job.run()
    assert job.committed == [{"id": chunk, "skip": "outsideFiscalYears"}]

  async def test_reads_no_imports_for_a_batch_without_invoices(self, job: MigrationJob) -> None:
    await job.start("visma", "customers", phase="import", fiscal_year_scope=self.FIRST_RUN)
    read = job.fakes.patch(worker, "_imported_invoice_scope", None)
    await job.chunk("customers", customer_dto("c1"))
    await job.run()
    assert read.calls == []
    assert await job.chunks() == {"c1": "done"}


class Pairing:
  """Imported invoices in the link phase: the credit note `own` whose provider named the one it credits."""

  def __init__(self, job: MigrationJob) -> None:
    self.job = job
    self.supplier = uuid4()

  async def party(self, table: str) -> UUID:
    kind = "customer_type" if table == "customers" else "supplier_type"
    row = {"company_id": self.job.company_id, "user_id": self.job.user.id, "name": f"Part {uuid4()}", kind: "swedish_business"}
    return await insert_row(self.job.session, table, **row)

  async def sales(self, number: str, total: int, **over: Any) -> str:
    row = {"customer_id": await self.party("customers"), "invoice_number": number, "document_type": "invoice", "status": "sent", "currency": "SEK"}
    row |= {"invoice_date": date(2026, 3, 1), "due_date": date(2026, 3, 31), "subtotal": total, "vat_amount": 0, "total": total}
    return await self.insert("invoices", row | over)

  async def purchase(self, number: str | None, total: int, supplier: UUID, *, credit: bool = False, **over: Any) -> str:
    row = {"supplier_id": supplier, "supplier_invoice_number": number, "status": "credited" if credit else "registered", "currency": "SEK"}
    row |= {"invoice_date": date(2026, 3, 1), "due_date": date(2026, 3, 31), "subtotal": total, "vat_amount": 0, "total": total}
    row |= {"is_credit_note": credit, "arrival_number": await count(self.job, "supplier_invoices") + 1}
    return await self.insert("supplier_invoices", row | over)

  async def insert(self, table: str, row: dict[str, Any]) -> str:
    return str(await insert_row(self.job.session, table, company_id=self.job.company_id, user_id=self.job.user.id, **row))

  def chunk(self, resource: str, target: str | None, ref: dict[str, Any] | None) -> dict[str, Any]:
    return {
      "id": str(uuid4()),
      "resource": resource,
      "source_id": "cn-src",
      "payload": "",
      "target_id": target,
      "receipt": {"link": {"creditedInvoiceRef": ref}},
    }

  async def pair(self, *chunks: dict[str, Any]) -> None:
    job = {"id": self.job.id, "company_id": str(self.job.company_id), "provider": self.job.provider}
    await pair_migrated_credit_notes(self.job.worker_session, job, chunks, time.time() * 1000 + 5000)

  async def credited(self, table: str, invoice: str) -> str | None:
    found = await self.job.session.execute(text(f"SELECT credited_invoice_id FROM {table} WHERE id = CAST(:id AS uuid)"), {"id": invoice})
    value = found.scalar_one()
    return str(value) if value else None


REF = {"id": "inv-src", "invoiceNumber": "IN-2024-001"}


class TestPairMigratedCreditNotes:
  """crm#110: chunks import in id order, so the invoice a kreditfaktura credits may be inserted after it."""

  async def test_resolves_the_credited_invoice_through_the_jobs_own_chunks_and_pairs_the_rows(self, job: MigrationJob) -> None:
    await job.start("visma", "salesInvoices", phase="link")
    pairing = Pairing(job)
    original, decoy = await pairing.sales("A-1", 1000), await pairing.sales("IN-2024-001", 1000)
    own = await pairing.sales("K-1", -500, status="credited")
    await job.chunk("salesInvoices", source_id="inv-src", state="imported", target_id=UUID(original))
    await pairing.pair(pairing.chunk("salesInvoices", own, REF))
    assert await pairing.credited("invoices", own) == original != decoy

  async def test_falls_back_to_the_invoice_number_when_the_source_id_is_unknown_to_this_job(self, job: MigrationJob) -> None:
    await job.start("visma", "salesInvoices", phase="link")
    pairing = Pairing(job)
    original, own = await pairing.sales("IN-2024-001", 1000), await pairing.sales("K-1", -500, status="credited")
    await pairing.pair(pairing.chunk("salesInvoices", own, REF))
    assert await pairing.credited("invoices", own) == original

  async def test_pairs_nothing_when_nothing_matches_or_the_row_is_not_a_referenced_credit_note(self, job: MigrationJob) -> None:
    """An invoice number is unique per company here, so the ambiguous case is the supplier's, below."""
    await job.start("visma", "salesInvoices", phase="link")
    pairing = Pairing(job)
    await pairing.sales("IN-1", 1000)
    own = await pairing.sales("K-1", -500, status="credited")
    await pairing.pair(pairing.chunk("salesInvoices", own, REF))
    assert await pairing.credited("invoices", own) is None
    named = {"id": "x", "invoiceNumber": "IN-1"}
    await pairing.pair(pairing.chunk("customers", own, named), pairing.chunk("salesInvoices", own, None), pairing.chunk("salesInvoices", None, named))
    assert await pairing.credited("invoices", own) is None

  async def test_pairs_nothing_when_the_number_is_ambiguous(self, job: MigrationJob) -> None:
    await job.start("visma", "supplierInvoices", phase="link")
    pairing = Pairing(job)
    supplier = await pairing.party("suppliers")
    # A credited invoice leaves the number's unique index, so another may take it.
    await pairing.purchase("311", 5000, supplier, status="credited")
    await pairing.purchase("311", 5000, supplier)
    own = await pairing.purchase("K-1", 1250, supplier, credit=True)
    await pairing.pair(pairing.chunk("supplierInvoices", own, {"id": "311", "invoiceNumber": "311"}))
    assert await pairing.credited("supplier_invoices", own) is None

  async def test_leaves_a_pair_the_credit_cap_refuses_unpaired_and_carries_on_but_still_fails_on_any_other_write_error(
    self, job: MigrationJob, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await job.start("visma", "salesInvoices", phase="link")
    pairing = Pairing(job)
    original = await pairing.sales("IN-2024-001", 1000)
    too_large, fits = await pairing.sales("K-1", -2500, status="credited"), await pairing.sales("K-2", -500, status="credited")
    await pairing.pair(pairing.chunk("salesInvoices", too_large, REF), pairing.chunk("salesInvoices", fits, REF))
    assert await pairing.credited("invoices", too_large) is None
    assert await pairing.credited("invoices", fits) == original
    # Any other failure of the write: a target that is no id at all.
    job.fakes.patch(worker, "_credited_invoice", "no-uuid")
    other = await pairing.sales("K-3", -100, status="credited")
    with pytest.raises(DBAPIError):
      await pairing.pair(pairing.chunk("salesInvoices", other, REF))


class TestPairMigratedSupplierCreditNotes:
  """#2838: supplier_invoices has no credit cap trigger and a supplier's invoice number is unique per supplier only, so the
  pass checks the pair itself."""

  REF = {"id": "311", "invoiceNumber": "311"}

  async def test_pairs_through_the_jobs_own_chunks_on_supplier_invoices(self, job: MigrationJob) -> None:
    await job.start("visma", "supplierInvoices", phase="link")
    pairing = Pairing(job)
    supplier = await pairing.party("suppliers")
    original, own = await pairing.purchase("F-9", 5000, supplier), await pairing.purchase("K-1", 1250, supplier, credit=True)
    await job.chunk("supplierInvoices", source_id="311", state="imported", target_id=UUID(original))
    await pairing.pair(pairing.chunk("supplierInvoices", own, self.REF))
    assert await pairing.credited("supplier_invoices", own) == original

  async def test_resolves_a_number_only_among_the_same_suppliers_ordinary_invoices(self, job: MigrationJob) -> None:
    await job.start("visma", "supplierInvoices", phase="link")
    pairing = Pairing(job)
    supplier, other = await pairing.party("suppliers"), await pairing.party("suppliers")
    await pairing.purchase("311", 5000, other)
    await pairing.purchase("311", 5000, supplier, credit=True)
    original, own = await pairing.purchase("311", 5000, supplier), await pairing.purchase("K-1", 1250, supplier, credit=True)
    await pairing.pair(pairing.chunk("supplierInvoices", own, self.REF))
    assert await pairing.credited("supplier_invoices", own) == original

  async def test_pairs_a_fortnox_credit_note_on_the_lopnummer_it_names_before_any_supplier_number(self, job: MigrationJob) -> None:
    """crm#1157"""
    await job.start("fortnox", "supplierInvoices", phase="link")
    pairing = Pairing(job)
    supplier = await pairing.party("suppliers")
    await pairing.purchase("311", 5000, supplier)
    original = await pairing.purchase("F-9", 5000, supplier, fortnox_number="311")
    own = await pairing.purchase("K-1", 1250, supplier, credit=True, fortnox_number="312")
    await pairing.pair(pairing.chunk("supplierInvoices", own, self.REF))
    assert await pairing.credited("supplier_invoices", own) == original

  async def test_still_pairs_a_fortnox_credit_note_on_the_lopnummer_once_the_suppliers_own_number_is_the_invoice_number(self, job: MigrationJob) -> None:
    """crm#1157 step 2: Fortnox's CreditReference names a löpnummer, and no number of the supplier's."""
    await job.start("fortnox", "supplierInvoices", phase="link")
    pairing = Pairing(job)
    supplier = await pairing.party("suppliers")
    original = await pairing.purchase("F-9", 5000, supplier, fortnox_number="311")
    own = await pairing.purchase("K-5531", 1250, supplier, credit=True, fortnox_number="312")
    await pairing.pair(pairing.chunk("supplierInvoices", own, {"id": "311"}))
    assert await pairing.credited("supplier_invoices", own) == original

  async def test_falls_back_for_fortnox_only_to_a_row_imported_before_the_lopnummer_column(self, job: MigrationJob) -> None:
    await job.start("fortnox", "supplierInvoices", phase="link")
    pairing = Pairing(job)
    supplier = await pairing.party("suppliers")
    own = await pairing.purchase("K-1", 1250, supplier, credit=True, fortnox_number="312")
    named = await pairing.purchase("311", 5000, supplier, fortnox_number="400")
    await pairing.pair(pairing.chunk("supplierInvoices", own, self.REF))
    assert await pairing.credited("supplier_invoices", own) is None
    await job.session.execute(text("UPDATE supplier_invoices SET fortnox_number = NULL WHERE id = CAST(:id AS uuid)"), {"id": named})
    await pairing.pair(pairing.chunk("supplierInvoices", own, self.REF))
    assert await pairing.credited("supplier_invoices", own) == named

  @pytest.mark.parametrize(
    "named",
    [
      pytest.param({"another_supplier": True}, id="another supplier's invoice"),
      pytest.param({"credit": True}, id="another credit note"),
      pytest.param({"currency": "EUR"}, id="an invoice in another currency"),
      pytest.param({"total": 1000}, id="an invoice smaller than the credit"),
    ],
  )
  async def test_never_pairs_with(self, job: MigrationJob, named: dict[str, Any]) -> None:
    await job.start("visma", "supplierInvoices", phase="link")
    pairing = Pairing(job)
    supplier = await pairing.party("suppliers")
    holder = await pairing.party("suppliers") if named.pop("another_supplier", False) else supplier
    original = await pairing.purchase("F-9", named.pop("total", 5000), holder, **named)
    own = await pairing.purchase("K-1", 1250, supplier, credit=True)
    await job.chunk("supplierInvoices", source_id="311", state="imported", target_id=UUID(original))
    await pairing.pair(pairing.chunk("supplierInvoices", own, self.REF))
    assert await pairing.credited("supplier_invoices", own) is None

  async def test_never_points_an_unflagged_row_at_an_original_and_pairs_nothing_without_a_reference(self, job: MigrationJob) -> None:
    await job.start("visma", "supplierInvoices", phase="link")
    pairing = Pairing(job)
    supplier = await pairing.party("suppliers")
    original = await pairing.purchase("F-9", 5000, supplier)
    unflagged, credit = await pairing.purchase("K-1", 1250, supplier), await pairing.purchase("K-2", 1250, supplier, credit=True)
    await job.chunk("supplierInvoices", source_id="311", state="imported", target_id=UUID(original))
    await pairing.pair(pairing.chunk("supplierInvoices", unflagged, self.REF), pairing.chunk("supplierInvoices", credit, None))
    assert await pairing.credited("supplier_invoices", unflagged) is None
    assert await pairing.credited("supplier_invoices", credit) is None


async def test_carries_the_providers_reference_into_the_receipt_and_reports_only_a_reference_less_credit_note_as_unlinked(job: MigrationJob) -> None:
  await job.start("visma", "salesInvoices", phase="import")
  ref = {"id": "inv-1", "invoiceNumber": "IN-2024-001"}
  await job.chunk("salesInvoices", invoice_dto("cn-1", invoiceTypeCode="381", creditedInvoiceRef=ref))
  await job.chunk("salesInvoices", invoice_dto("cn-2", invoiceTypeCode="381"))
  await job.run()
  receipts = await job.chunks("receipt")
  assert receipts["cn-1"]["link"]["creditedInvoiceRef"] == ref
  assert [receipts[source]["warnings"]["creditNoteUnlinked"] for source in ("cn-1", "cn-2")] == [False, True]


SOURCE_RATE = {
  "total": 1000,
  "totalSek": 11234.5,
  "subtotalSek": 11234.5,
  "vatAmountSek": 0,
  "exchangeRate": 11.2345,
  "exchangeRateDate": "2026-05-04",
  "previousTotalSek": 11200,
  "previousExchangeRate": 11.2,
}


class TestLinkPhaseAtTheSourceRate:
  """crm#1039: a foreign-currency invoice the linker links at the source's rate commits through the function that also writes
  the SEK amount its verifikat books. The TS's fallback for a database without that function (PGRST202) has no counterpart:
  the function ships with the code."""

  async def linking(self, job: MigrationJob, **over: Any) -> str:
    await job.start("visma", "salesInvoices", phase="link")
    target = uuid4()
    link = {"kind": "customer", "sourceVoucher": {"series": "B", "number": 501}, "invoiceDate": "2026-05-04", "totalSek": 11200, "currencyCode": "EUR"}
    chunk = await job.chunk("salesInvoices", source_id="source", state="imported", target_id=target, receipt={"link": link})
    report = {"invoiceId": str(target), "kind": "customer", "invoiceNumber": "F-1", "outcome": "linked", "journalEntryId": str(uuid4()), **over}
    job.fakes.patch(worker, "link_migrated_registration_vouchers", {"reports": [report]})
    self.report = report

    async def done(*_args: Any) -> None:
      await job.set_chunks("done")

    job.instead |= dict.fromkeys(("commit_provider_migration_source_rate_links", "commit_provider_migration_followup"), done)
    return chunk

  def commits(self, job: MigrationJob) -> list[str]:
    return [name for name in job.order if name.startswith("commit_provider_migration_")]

  async def test_commits_the_batch_through_commit_provider_migration_source_rate_links_with_the_values_the_invoice_takes(self, job: MigrationJob) -> None:
    chunk = await self.linking(job, sourceRate=SOURCE_RATE)
    await job.run()
    assert self.commits(job) == ["commit_provider_migration_source_rate_links"]
    expected = {"id": chunk, "journal_entry_id": self.report["journalEntryId"], "report": self.report}
    assert job.named("commit_provider_migration_source_rate_links") == [([expected],)]
    assert await job.is_(state="completed")

  async def test_does_not_swallow_any_other_failure_of_the_function(self, job: MigrationJob) -> None:
    await self.linking(job, sourceRate=SOURCE_RATE)

    async def refused(*_args: Any) -> NoReturn:
      raise RpcError("could not serialize access", "40001")

    job.instead["commit_provider_migration_source_rate_links"] = refused
    await job.run()
    assert self.commits(job) == ["commit_provider_migration_source_rate_links"]
    assert await job.chunks() == {"source": "imported"}
    assert await job.is_(state="retry_wait")

  async def test_keeps_a_batch_without_source_rate_links_on_the_plain_follow_up(self, job: MigrationJob) -> None:
    await self.linking(job)
    await job.run()
    assert self.commits(job) == ["commit_provider_migration_followup"]


class TestSupplierCreditNotesInTheImportPhase:
  """#2838: the receipt carries what the registration voucher must show (a credit note DEBITS 2440), and one the company
  already holds in the shape written before the sign was normalised is not inserted a second time."""

  def credit(self) -> dict[str, Any]:
    lines = [line(-1000, unitPrice=sek(-1000))]
    dto = invoice_dto("scn-1", net=-1000, vat=-250, invoiceNumber="K-77", issueDate="2026-03-10", invoiceTypeCode="381", lines=lines)
    return {**dto, "supplier": {"name": "Leverantör AB", "identifications": []}, "_raw": {"supplierRef": {"id": "supplier"}}}

  async def test_hands_the_registration_link_the_negated_total_and_flags_the_reference_less_credit_note_unlinked(self, job: MigrationJob) -> None:
    await job.start("bokio", "supplierInvoices", phase="import")
    job.fakes.patch(worker, "link_migrated_registration_vouchers", {"reports": []})
    await job.chunk("supplierInvoices", self.credit())
    await job.run()
    [record] = job.committed
    assert (record["row"]["total"], record["row"]["is_credit_note"]) == (Decimal(1250), True)
    assert (record["link"]["kind"], record["link"]["totalSek"]) == ("supplier", -1250)
    assert record["warnings"]["creditNoteUnlinked"] is True

  async def test_skips_a_credit_note_the_company_already_holds_with_the_providers_negative_total(self, job: MigrationJob) -> None:
    await job.start("bokio", "supplierInvoices", phase="import")
    pairing = Pairing(job)
    await pairing.purchase("K-77", -1250, await pairing.party("suppliers"), invoice_date=date(2026, 3, 10), status="credited")
    chunk = await job.chunk("supplierInvoices", self.credit())
    await job.run()
    assert job.committed == [{"id": chunk, "skip": "creditNoteInOldShape"}]
    assert await count(job, "supplier_invoices") == 1

  async def test_asks_nothing_of_the_database_for_an_ordinary_supplier_invoice(self, job: MigrationJob) -> None:
    await job.start("bokio", "supplierInvoices", phase="import")
    job.fakes.patch(worker, "link_migrated_registration_vouchers", {"reports": []})
    asked = job.fakes.patch(worker, "_has_pre_normalisation_credit_note", True)
    await job.chunk("supplierInvoices", invoice_dto("si-1"))
    await job.run()
    assert asked.calls == []
    assert job.committed[0]["link"]["totalSek"] == 125


class TestRecordsTheReviewLists:
  """PH 143, PH 145, PH 149: which records fail, and what the worker keeps with them so the wizard can say why."""

  async def test_imports_a_sales_invoice_with_no_rows_at_the_source_as_its_header_instead_of_refusing_it(self, job: MigrationJob) -> None:
    await job.start("visma", "salesInvoices", phase="import")
    await job.chunk("salesInvoices", invoice_dto("rowless", net=1000, vat=250, lines=[]))
    await job.run()
    [record] = job.committed
    assert (record["items"], record["warnings"]["linesMissing"]) == ([], True)
    assert await job.is_(state="completed")
    assert await count(job, "invoices") == 1

  async def test_still_refuses_a_sales_invoice_whose_rows_the_mapper_could_not_keep(self, job: MigrationJob, monkeypatch: pytest.MonkeyPatch) -> None:
    await job.start("visma", "salesInvoices", phase="import")
    real = worker.map_sales_invoice

    def dropping(*args: Any) -> Any:
      return dataclasses.replace(real(*args), items=[])

    monkeypatch.setattr(worker, "map_sales_invoice", dropping)
    chunk = await job.chunk("salesInvoices", invoice_dto("dropped"))
    await job.run()
    assert job.committed == [{"id": chunk, "error": "MIGRATION_SOURCE_LINES_MISSING"}]

  async def test_sends_a_new_supplier_invoice_without_a_number_on_to_the_commit_with_a_null_number(self, job: MigrationJob) -> None:
    await job.start("bokio", "supplierInvoices", phase="import")
    job.fakes.patch(worker, "link_migrated_registration_vouchers", {"reports": []})
    await job.chunk("supplierInvoices", invoice_dto("si-nonumber", invoiceNumber=""))
    await job.run()
    [record] = job.committed
    assert (record["row"]["supplier_invoice_number"], "error" in record) == (None, False)
    assert await count(job, "supplier_invoices") == 1

  async def linking(self, job: MigrationJob, **report: Any) -> tuple[str, dict[str, Any]]:
    await job.start("visma", "salesInvoices", phase="link")
    target = uuid4()
    link = {"kind": "customer", "invoiceDate": "2026-02-03", "totalSek": 11200, "currencyCode": "EUR", "sourceVoucher": {"series": "K", "number": 4}}
    chunk = await job.chunk("salesInvoices", source_id="inv-1", state="imported", target_id=target, receipt={"link": link})
    found = {"invoiceId": str(target), "kind": "customer", "invoiceNumber": "1001", **report}
    job.fakes.patch(worker, "link_migrated_registration_vouchers", {"reports": [found]})
    return chunk, found

  async def test_keeps_what_a_voucher_link_review_found_so_the_review_can_say_why(self, job: MigrationJob) -> None:
    chunk, _ = await self.linking(job, outcome="amountMismatch", reason="net debit on 151x is 11240", bookedSek=11240, expectedSek=11200)
    await job.run()
    review = {"kind": "registration", "outcome": "amountMismatch", "bookedSek": 11240, "expectedSek": 11200}
    [([record],)] = job.named("commit_provider_migration_followup")
    assert (record["id"], record["error"], record["review"]) == (chunk, "MIGRATION_REGISTRATION_REVIEW", review)
    assert (await job.chunks("receipt"))["inv-1"]["review"] == review
    assert await job.chunks("error_code") == {"inv-1": "MIGRATION_REGISTRATION_REVIEW"}
    assert await job.is_(state="needs_attention")

  async def test_hands_the_followup_the_reversed_copy_a_registration_link_moves_from_inside_the_report(self, job: MigrationJob) -> None:
    live, copy = str(uuid4()), str(uuid4())
    chunk, report = await self.linking(job, outcome="linked", journalEntryId=live, replacesJournalEntryId=copy)

    async def done(*_args: Any) -> None:
      await job.set_chunks("done")

    job.instead["commit_provider_migration_followup"] = done
    await job.run()
    assert job.named("commit_provider_migration_followup") == [([{"id": chunk, "journal_entry_id": live, "report": report}],)]
    assert report["replacesJournalEntryId"] == copy

  async def test_keeps_why_a_payment_needs_review(self, job: MigrationJob) -> None:
    await job.start("visma", "supplierInvoices", phase="reconcile")
    target = uuid4()
    chunk = await job.chunk("supplierInvoices", source_id="si-1", state="linked", target_id=target)
    item = {"supplier_invoice_id": str(target), "supplier_invoice_number": "1", "reason": "multiple_candidates", "candidates": []}
    job.fakes.patch(worker, "reconcile_supplier_invoice_vouchers", {"links": [], "review": [item]})
    await job.run()
    review = {"kind": "payment", "reason": "multiple_candidates"}
    [(records,)] = job.named("commit_provider_migration_followup")
    assert records == [{"id": chunk, "payment": None, "error": "MIGRATION_PAYMENT_REVIEW", "review": review}]
    assert (await job.chunks("receipt"))["si-1"]["review"] == review


class TestANumberLessBokioDraft:
  """crm#1084"""

  DRAFT = "cec22965-5dc1-4e13-bde6-4d51c7d7a680"

  @pytest.mark.parametrize(
    "stored",
    [
      pytest.param(True, id="keeps the Bokio id an older import stored as its number, so the commit adopts that invoice"),
      pytest.param(False, id="goes to the commit with no number when nothing is stored under its id"),
    ],
  )
  async def test_a_draft(self, job: MigrationJob, stored: bool) -> None:
    await job.start("bokio", "salesInvoices", phase="import")
    if stored:
      header = {"invoice_date": date(2025, 2, 18), "status": "draft"}
      await Pairing(job).sales(self.DRAFT, 125, **header)
    await job.chunk(
      "salesInvoices", invoice_dto(self.DRAFT, invoiceNumber="", status="draft", issueDate="2025-02-18", _raw={"customerRef": {"id": "customer"}})
    )
    await job.run()
    assert job.committed[0]["row"]["invoice_number"] == (self.DRAFT if stored else None)
    assert await count(job, "invoices") == 1
    assert await job.is_(state="completed")


class TestAnInvoiceOnlyImportIntoAHandMadeCustomerRegister:
  """crm#1294. Fortnox puts a privatperson's personnummer in the invoice's OrganisationNumber field (here Skatteverket's
  published test personnummer)."""

  async def seed(self, job: MigrationJob) -> UUID:
    card = await insert_row(
      job.session,
      "customers",
      company_id=job.company_id,
      user_id=job.user.id,
      name="Anna Exempel",
      customer_type="individual",
      personal_number=encrypt_customer_personal_number("195001182046"),
      customer_number="2329",
      created_at=datetime(2026, 10, 18, 7, 44, tzinfo=UTC),
    )
    await job.start("fortnox", "salesInvoices", phase="import", created_at=datetime(2026, 10, 18, 8, 32, tzinfo=UTC))
    customer = {"name": "Anna  Exempel ", "identifications": [{"id": "19500118-2046", "schemeId": "SE:ORGNR"}]}
    await job.chunk("salesInvoices", invoice_dto("1001", customer=customer, _raw={"CustomerNumber": "2329"}))
    return card

  async def test_maps_the_invoice_customer_onto_the_hand_made_card_before_the_commit_instead_of_a_stub(self, job: MigrationJob) -> None:
    card = await self.seed(job)
    await job.run()
    assert job.order.index("adopt_provider_migration_invoice_party") < job.order.index("commit_provider_migration_records")
    [adoption] = [args for name, args, _ in job.calls if name == "adopt_provider_migration_invoice_party"]
    assert adoption == (job.id, "2329", str(card))
    assert job.committed[0]["party_source_id"] == "2329"
    held = await job.session.execute(text("SELECT customer_id FROM invoices WHERE company_id = :c"), {"c": job.company_id})
    assert held.scalar_one() == card
    assert await count(job, "customers") == 1

  async def test_leaves_an_existing_mapping_as_it_is_on_a_re_run(self, job: MigrationJob) -> None:
    await self.seed(job)
    stub = await Pairing(job).party("customers")
    facts = {"provider": "fortnox", "account_key": "5560000000", "resource": "customers", "source_id": "2329", "target_id": stub}
    await insert_row(job.session, "migration_source_records", company_id=job.company_id, user_id=job.user.id, **facts)
    await job.run()
    assert "adopt_provider_migration_invoice_party" not in job.order
    assert job.committed[0]["party_source_id"] == "2329"
    held = await job.session.execute(text("SELECT customer_id FROM invoices WHERE company_id = :c"), {"c": job.company_id})
    assert held.scalar_one() == stub


class TestTheWorkerDeadlineReachesTheProviderRequest:
  """migration-job-worker-budget.test.ts. With only the outer wait, a 60 s register-page attempt (and its two retries) kept
  running after the job was released, next to the cron minute that resumed the same page. The fetcher and
  the Visma client are the real ones here."""

  async def test_aborts_the_register_page_at_the_deadline_releases_the_job_as_a_stall_and_starts_no_retry_afterwards(
    self, job: MigrationJob, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    short_reserves(monkeypatch)
    await job.start("visma", "supplierInvoices", next_page=4)
    requested: list[str] = []
    aborted: list[bool] = []

    async def unanswered(request: httpx.Request) -> NoReturn:
      requested.append(str(request.url))
      try:
        await asyncio.Event().wait()
      except asyncio.CancelledError:
        aborted.append(True)
        raise
      raise AssertionError("unreachable")

    provider_site(monkeypatch)
    monkeypatch.setattr(fetch_module, "_client", httpx.AsyncClient(transport=httpx.MockTransport(unanswered), timeout=None))
    job.fakes.fetch_migration_page.answer = fetch_migration_page
    await job.run(HUNG_REQUEST_RUN_MS)
    [url] = requested
    assert "/supplierinvoices?%24page=4&%24pagesize=1000" in url
    assert aborted == [True]
    assert await job.is_(state="retry_wait", next_page=4, failures=1, error_code="MIGRATION_STALLED")
    assert await job.chunks() == {}
    [yielded] = job.logged("migration yielded")
    assert {"code": "MIGRATION_STALLED", "needsAttention": False, "resource": "supplierInvoices", "page": 4}.items() <= yielded.items()
    # Past the backoff of a failed attempt (1 s): no second one.
    await asyncio.sleep(1.5)
    assert len(requested) == 1

  async def test_accepts_a_register_page_that_answers_after_20_s_beyond_the_old_15_s_limit(self, job: MigrationJob) -> None:
    await job.start()
    # A 30 s run: the page lands at 20 s, then the loop has no room for another step.
    job.fakes.fetch_migration_page.answer = takes(job, 20_000, page_of(customer_dto("customer-1")))
    await job.run(30_000)
    assert len(job.fakes.fetch_migration_page.calls) == 1
    assert await job.chunks() == {"customer-1": "pending"}
    assert await job.is_(phase="import", state="queued", failures=0)
    assert job.logged("migration yielded") == []


class TestAJobTheClaimParked:
  """migration-job-worker-parked.test.ts. A job whose worker is ended every run never reaches a release; the claim counts the
  lapsed lease and parks the job on the fifth. The worker reports it once and leaves it alone."""

  async def parked(self, job: MigrationJob) -> None:
    await job.start("fortnox", "customers", "salesInvoices", resource_index=2, next_page=7, attempt=8, failures=4)
    await job.session.execute(
      text(
        """UPDATE migration_jobs SET state = 'running', worker_id = uuid_generate_v4(), lease_until = now() - interval '1 minute',
                  claim_mark = concat_ws('/', phase, resource_index, next_page, '') WHERE id = CAST(:j AS uuid)"""
      ),
      {"j": job.id},
    )

  async def test_is_reported_once_as_an_error_and_not_worked_no_consent_read_no_release(self, job: MigrationJob) -> None:
    await self.parked(job)
    assert await job.run(alone=False) == {"jobs": 0, "batches": 0}
    [parked] = job.logged("migration job parked: its worker was ended five runs in a row without moving it", "error")
    expected = {"jobId": job.id, "companyId": str(job.company_id), "phase": "discover", "resource": "salesInvoices", "page": 7}
    assert (expected | {"failures": 5, "code": "MIGRATION_LEASE_LAPSED"}).items() <= parked.items()
    assert job.fakes.resolve_consent.calls == []
    assert job.order == ["claim_provider_migration_job", "claim_provider_migration_job"]
    assert await job.is_(state="needs_attention")

  async def test_ends_a_run_for_that_one_job_without_claiming_another(self, job: MigrationJob) -> None:
    await self.parked(job)
    await job.run()
    assert job.order == ["claim_provider_migration_job"]
