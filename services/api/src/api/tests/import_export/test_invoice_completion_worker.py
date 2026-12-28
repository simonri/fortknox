"""Port of src/extensions/general/arcim-migration/lib/__tests__/invoice-completion-worker.test.ts: the hourly invoice-row
pass. The provider is replaced; the queue, the receipts and the invoices are the real tables, which the TS mocked. The TS
advanced a fake clock to a deadline; here the budgets are shortened and really run out."""

import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any, NoReturn
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.common.abort import race_signal
from api.common.execution_budget import execution_budget_signal, query_in_execution_budget
from api.invoices import completion_work
from api.migration_providers import invoice_completion_worker as worker
from api.migration_providers import provider_client, provider_data_fetcher
from api.migration_providers.provider_errors import FortnoxApiError, ProviderCallError
from api.models.user import User
from api.tests.fixtures.database import get_database_url
from api.tests.import_export.arcim import Fake, Fakes, ProviderApiError, insert_bare_invoice, insert_consent, insert_row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

ACCOUNT = "syntheticaccount"
PARKED = "invoice lines given up on: the invoices stay without rows"


def in_ms(ms: float) -> float:
  return time.time() * 1000 + ms


def detail_of(number: str, **over: Any) -> dict[str, Any]:
  def sek(value: float) -> dict[str, Any]:
    return {"value": value, "currencyCode": "SEK"}

  line = {"id": "1", "description": "Synthetic line", "quantity": 1, "unitCode": "st", "unitPrice": sek(1000), "lineExtensionAmount": sek(1000)}
  return {
    "id": number,
    "invoiceNumber": number,
    "issueDate": "2026-09-01",
    "currencyCode": "SEK",
    "status": "paid",
    "supplier": {"name": "Synthetic supplier", "identifications": []},
    "customer": {"name": "Synthetic customer", "identifications": []},
    "lines": [{**line, "taxPercent": 25}],
    "taxTotal": {"taxAmount": sek(250)},
    "legalMonetaryTotal": {"lineExtensionAmount": sek(1000), "taxInclusiveAmount": sek(1250), "payableAmount": sek(1250)},
    "paymentStatus": {"paid": True, "balance": sek(0)},
    **over,
  }


def source_ref(number: str) -> dict[str, Any]:
  return {"id": number, "detailId": number, "invoiceNumber": number, "issueDate": "2026-09-01", "creditNote": False}


async def until_aborted(*_args: Any) -> NoReturn:
  """A provider that never answers, cut off by the budget as fetch is."""
  await race_signal(asyncio.Event().wait(), execution_budget_signal())
  raise AssertionError("unreachable")


class Company:
  """A company with a live consent and invoices without rows; `run` is one claimed pass over it."""

  def __init__(self, session: AsyncSession, worker_session: AsyncSession, company_id: UUID, user: User, fakes: Fakes) -> None:
    self.session, self.worker_session, self.id, self.user = session, worker_session, company_id, user
    self.fakes, self.provider, self.revision = fakes, "fortnox", uuid4()
    self.consent = ""
    self.invoices: dict[str, UUID] = {}

  async def seed(self, *numbers: str, provider: str = "fortnox", mapped: bool = True, listed: bool = True) -> None:
    """`mapped`: each invoice has a source record of the migration. `listed`: the provider's register is already scanned."""
    self.provider = provider
    self.consent = await insert_consent(self.session, self.id, provider=provider, org_number="synthetic-account")
    await self.session.execute(
      text("INSERT INTO provider_consent_tokens (consent_id, provider, access_token, credential_revision) VALUES (:c, :p, 'sealed', :r)"),
      {"c": self.consent, "p": provider, "r": self.revision},
    )
    for number in numbers:
      self.invoices[number] = invoice_id = await insert_bare_invoice(self.session, self.id, self.user.id, number)
      if mapped:
        facts = {"provider": provider, "account_key": ACCOUNT, "resource": "salesInvoices", "source_id": number, "target_id": invoice_id}
        await insert_row(self.session, "migration_source_records", company_id=self.id, user_id=self.user.id, **facts)
    await completion_work.enqueue_invoice_completion_work(self.session)
    if listed:
      await self.session.execute(text("UPDATE invoice_completion_work SET next_page = NULL, scanned_at = now() WHERE company_id = :c"), {"c": self.id})
    self.connect()

  def connect(self, **over: Any) -> None:
    consent = {"id": self.consent, "provider": self.provider, "org_number": "synthetic-account"}
    self.fakes.resolve_consent.answer = {
      "consent": consent,
      "accessToken": "synthetic-token",
      "providerCompanyId": "synthetic-account",
      "credentialRevision": str(self.revision),
      **over,
    }

  async def run(self, budget_ms: float = 120_000) -> dict[str, Any]:
    await self.session.execute(text("UPDATE invoice_completion_work SET next_attempt_at = now(), lease_until = NULL WHERE company_id = :c"), {"c": self.id})
    work: Any = await completion_work.claim_invoice_completion_work(self.session, uuid4())
    assert work is not None
    return await worker.complete_invoice_completion_work(self.worker_session, work, in_ms(budget_ms))

  async def rows_of(self, number: str) -> list[tuple[str, int]]:
    found = await self.session.execute(text("SELECT description, line_total FROM invoice_items WHERE invoice_id = :i"), {"i": self.invoices[number]})
    return [(row.description, int(row.line_total)) for row in found]

  async def outcomes(self) -> dict[str, str]:
    found = await self.session.execute(
      text("SELECT i.invoice_number, e.outcome FROM invoice_completion_entries e JOIN invoices i ON i.id = e.invoice_id WHERE e.company_id = :c"),
      {"c": self.id},
    )
    return {row.invoice_number: row.outcome for row in found if row.outcome}

  async def work(self) -> Any:
    return (
      await self.session.execute(
        text(
          """SELECT block_reason, blocked_revision, next_page, lease_until,
                    CAST(EXTRACT(epoch FROM next_attempt_at - clock_timestamp()) AS float) AS retry_in FROM invoice_completion_work WHERE company_id = :c"""
        ),
        {"c": self.id},
      )
    ).one()

  async def waits(self, seconds: int) -> bool:
    """Whether the company was released, unblocked, to be asked again in `seconds`."""
    work = await self.work()
    return work.block_reason is None and work.lease_until is None and seconds - 30 < work.retry_in <= seconds


@pytest_asyncio.fixture
async def worker_session(session: AsyncSession) -> AsyncIterator[AsyncSession]:
  """The worker's own session on the test's connection: its commits and rollbacks end savepoints of the test's transaction."""
  bound = AsyncSession(bind=await session.connection(), expire_on_commit=False, join_transaction_mode="create_savepoint")
  yield bound
  await bound.close()


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
  fakes = Fakes(monkeypatch)
  fakes.patch(provider_client, "resolve_consent")
  fakes.patch(provider_client, "fetch_company_info_direct")
  fakes.patch(provider_data_fetcher, "fetch_invoice_completion_detail", lambda _provider, _token, _company, source: detail_of(source["id"]))
  fakes.patch(provider_data_fetcher, "fetch_invoice_completion_page", {"sources": [], "nextPage": None, "nextPart": "invoices"})
  return fakes


@pytest.fixture
def detail(fakes: Fakes) -> Fake:
  return fakes.fetch_invoice_completion_detail


@pytest.fixture
def page(fakes: Fakes) -> Fake:
  return fakes.fetch_invoice_completion_page


@pytest.fixture
def acme(session: AsyncSession, worker_session: AsyncSession, company: UUID, user: User, fakes: Fakes) -> Company:
  return Company(session, worker_session, company, user, fakes)


def counts(summary: dict[str, Any]) -> dict[str, Any]:
  return {key: value for key, value in summary.items() if value and key not in ("companies", "scope")}


class TestResumableInvoiceCompletion:
  async def test_the_claimed_companies_are_completed_and_nothing_is_left_to_claim(self, acme: Company) -> None:
    await acme.seed("1", "2")
    summary = await worker.run_invoice_completion(acme.worker_session, in_ms(240_000))
    assert summary["companies"] == 1
    assert counts(summary) == {"completed": 2, "headersUpdated": 2, "historyAppended": 2}
    assert await acme.rows_of("1") == [("Synthetic line", 1000)]

  async def test_includes_the_initial_company_discovery_in_the_invocation_budget(self, acme: Company, monkeypatch: pytest.MonkeyPatch, fakes: Fakes) -> None:
    await acme.seed("1")
    queue = Fakes(monkeypatch)

    async def slow(*_args: Any) -> int:
      await asyncio.sleep(0.3)
      return 1

    queue.patch(completion_work, "enqueue_invoice_completion_work", slow)
    queue.patch(completion_work, "claim_invoice_completion_work")
    summary = await worker.run_invoice_completion(acme.worker_session, in_ms(worker.WRITE_RESERVE_MS + 5000 + 200))
    assert queue.order == ["enqueue_invoice_completion_work"]
    assert fakes.order == []
    assert summary["budgetReachedAt"] == "company-selection"

  async def test_a_cut_off_query_defers_the_company_and_leaves_the_session_usable(self, worker_id: str, fakes: Fakes, monkeypatch: pytest.MonkeyPatch) -> None:
    """Runs on a connection of its own: abandoning a statement costs the session its connection."""
    monkeypatch.setattr(worker, "QUERY_BUDGET_MS", 200)

    async def sleeps(session: AsyncSession, *_args: Any) -> None:
      await session.execute(text("SELECT pg_sleep(20)"))

    monkeypatch.setattr(completion_work, "load_invoice_completion_candidates", sleeps)
    engine = create_async_engine(get_database_url(worker_id))
    try:
      async with AsyncSession(engine) as own:
        work: Any = {"company_id": uuid4(), "consent_id": uuid4(), "provider": "fortnox", "account_key": ACCOUNT, "scan_id": uuid4()}
        summary = await worker.complete_invoice_completion_work(own, {**work, "part": "invoices", "next_page": None, "worker_id": uuid4()}, in_ms(120_000))
        assert summary["budgetReachedAt"] == "candidate-selection"
        assert summary["companiesFailed"] == 0
        assert fakes.order == []
        assert (await own.execute(text("SELECT 1"))).scalar_one() == 1
    finally:
      await engine.dispose()

  async def test_preserves_the_first_completion_when_the_next_detail_request_exhausts_the_budget(
    self, acme: Company, detail: Fake, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await acme.seed("1", "2")
    detail.once = [detail.answer, until_aborted]
    with monkeypatch.context() as short:
      short.setattr(worker, "WRITE_RESERVE_MS", 28_500)
      summary = await acme.run(30_000)
    assert counts(summary) == {"completed": 1, "headersUpdated": 1, "historyAppended": 1, "deferred": 1, "budgetReachedAt": "invoice-detail"}
    assert list((await acme.outcomes()).values()) == ["written"]
    assert (await acme.run())["completed"] == 1
    assert await acme.outcomes() == {"1": "written", "2": "written"}

  async def test_recovers_a_committed_receipt_when_the_persistence_response_is_lost(self, acme: Company, monkeypatch: pytest.MonkeyPatch) -> None:
    await acme.seed("1")
    monkeypatch.setattr(worker, "QUERY_BUDGET_MS", 1500)
    write = worker.complete_invoice_rows

    async def loses_the_reply(session: AsyncSession, **values: Any) -> dict[str, Any]:
      await write(session, **values)
      await session.commit()
      return await query_in_execution_budget(asyncio.Event().wait())  # type: ignore[arg-type, return-value]

    monkeypatch.setattr(worker, "complete_invoice_rows", loses_the_reply)
    summary = await acme.run()
    assert counts(summary) == {"completed": 1, "headersUpdated": 1, "historyAppended": 1, "budgetReachedAt": "persistence"}
    assert len(await acme.rows_of("1")) == 1

  async def test_resumes_at_the_saved_provider_page_and_never_matches_an_unfinished_scan(
    self, acme: Company, page: Fake, detail: Fake, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await acme.seed("1", mapped=False, listed=False)
    page.once = [{"sources": [source_ref("1")], "nextPage": 2, "nextPart": "invoices"}, until_aborted]
    with monkeypatch.context() as short:
      short.setattr(worker, "WRITE_RESERVE_MS", 28_500)
      summary = await acme.run(30_000)
    assert counts(summary) == {"pages": 1, "deferred": 1, "budgetReachedAt": "provider-listing"}
    assert (await acme.work()).next_page == 2
    assert detail.calls == []
    assert (await acme.run())["completed"] == 1
    assert [args[4] for args in page.args] == [1, 2, 2]
    assert await acme.outcomes() == {"1": "written"}

  async def test_does_not_defer_what_someone_else_filled_while_the_register_was_listed(self, acme: Company, page: Fake, detail: Fake) -> None:
    await acme.seed("1", mapped=False, listed=False)
    listed = page.answer

    async def filled_meanwhile(*_args: Any) -> dict[str, Any]:
      await insert_row(acme.session, "invoice_items", invoice_id=acme.invoices["1"], description="Filled by hand", quantity=1, unit_price=1000, line_total=1000)
      return listed

    page.answer = filled_meanwhile
    summary = await acme.run()
    assert page.calls
    assert detail.calls == []
    assert counts(summary) == {"pages": 1}
    assert await acme.rows_of("1") == [("Filled by hand", 1000)]

  async def test_records_empty_provider_lines_and_proceeds_to_another_invoice(self, acme: Company, detail: Fake) -> None:
    await acme.seed("1", "2")
    detail.answer = lambda _provider, _token, _company, source: detail_of(source["id"], **({"lines": []} if source["id"] == "1" else {}))
    with capture_logs() as logs:
      summary = await acme.run()
    assert (summary["providerEmpty"], summary["completed"], summary["failed"], summary["gaveUp"]) == (1, 1, 0, 0)
    assert await acme.outcomes() == {"1": "provider_empty", "2": "written"}
    assert [entry for entry in logs if entry["log_level"] == "error"] == []

  async def test_reports_an_invoice_parked_for_good_once_with_its_reason(self, acme: Company, detail: Fake) -> None:
    await acme.seed("1", "2")
    await insert_row(acme.session, "invoice_completion_entries", company_id=acme.id, invoice_id=acme.invoices["1"], attempts=6)
    detail.answer = lambda _provider, _token, _company, source: detail_of(source["id"], **({"lines": []} if source["id"] == "1" else {}))
    with capture_logs() as logs:
      summary = await acme.run()
    assert (summary["providerEmpty"], summary["gaveUp"], summary["completed"]) == (1, 1, 1)
    [error] = [entry for entry in logs if entry["log_level"] == "error"]
    facts = {"companyId": str(acme.id), "provider": "fortnox", "count": 1, "byReason": {"provider_empty": 1}, "invoiceIds": [str(acme.invoices["1"])]}
    assert error["event"] == PARKED
    assert facts.items() <= error.items()

  async def test_reports_a_concurrent_winner_without_counting_it_as_this_runs_completion(self, acme: Company, detail: Fake) -> None:
    await acme.seed("1")

    async def another_writer_wins(_provider: str, _token: str, _company: str, source: dict[str, Any]) -> dict[str, Any]:
      await insert_row(
        acme.session, "invoice_items", invoice_id=acme.invoices["1"], description="Wizard", quantity=1, unit="st", unit_price=1250, line_total=1250
      )
      return detail_of(source["id"])

    detail.answer = another_writer_wins
    summary = await acme.run()
    assert (summary["completed"], summary["alreadyCompleted"], summary["historyAppended"]) == (0, 1, 0)
    assert await acme.rows_of("1") == [("Wizard", 1250)]

  @pytest.mark.parametrize("over", [{"issueDate": "2025-09-01"}, {"invoiceNumber": "9"}, {"id": "9"}])
  async def test_rejects_a_source_whose_detail_no_longer_matches(self, acme: Company, detail: Fake, over: dict[str, str]) -> None:
    await acme.seed("1")
    detail.answer = {**detail_of("1"), **over}
    summary = await acme.run()
    assert (summary["completed"], summary["unmatched"]) == (0, 1)
    assert await acme.rows_of("1") == []

  async def test_never_guesses_between_two_sources_or_without_one(self, acme: Company, page: Fake, detail: Fake) -> None:
    await acme.seed("1", "2", mapped=False, listed=False)
    page.answer = {"sources": [source_ref("1"), {**source_ref("1"), "id": "other"}], "nextPage": None, "nextPart": "invoices"}
    summary = await acme.run()
    assert (summary["ambiguous"], summary["unmatched"], summary["completed"]) == (1, 1, 0)
    assert detail.calls == []

  async def test_a_failed_detail_is_recorded_and_the_next_invoice_goes_on(self, acme: Company, detail: Fake) -> None:
    await acme.seed("1", "2")
    detail.once = [FortnoxApiError("Fortnox API error: 500", 500)]
    summary = await acme.run()
    assert (summary["failed"], summary["completed"], summary["companiesFailed"]) == (1, 1, 0)

  async def test_stops_when_the_connection_opens_another_account(self, acme: Company, detail: Fake) -> None:
    await acme.seed("1")
    acme.connect(consent={"provider": "fortnox", "org_number": "another-account"})
    assert (await acme.run())["companiesFailed"] == 1
    assert detail.calls == []
    assert await acme.waits(3600)


def expired(revision: UUID, provider: str = "fortnox") -> ProviderCallError:
  return ProviderCallError("PROVIDER_AUTH_EXPIRED", provider, "expired", provider_code="invalid_grant", credential_revision=str(revision))


def refused_by_fortnox(status: int, code: int, message: str = "") -> FortnoxApiError:
  return FortnoxApiError("denied", status, json.dumps({"ErrorInformation": {"message": message, "code": code}}))


class TestFortnoxCompletionRecovery:
  async def test_records_one_definitive_failure_for_the_revision_that_failed(self, acme: Company, fakes: Fakes) -> None:
    await acme.seed("1")
    fakes.resolve_consent.answer = expired(acme.revision)
    summary = await acme.run()
    assert (summary["companiesBlocked"], summary["completed"]) == (1, 0)
    work = await acme.work()
    assert (work.block_reason, work.blocked_revision) == ("PROVIDER_AUTH_EXPIRED", acme.revision)
    assert fakes.order == ["resolve_consent"]

  @pytest.mark.parametrize(
    ("status", "code", "reason"),
    [
      (400, 2001103, "PROVIDER_LICENSE_MISSING"),
      (400, 2001101, "PROVIDER_RESOURCE_FORBIDDEN"),
      (400, 2000663, "PROVIDER_RESOURCE_FORBIDDEN"),
      (403, 2000663, "PROVIDER_RESOURCE_FORBIDDEN"),
    ],
  )
  async def test_stops_at_the_first_documented_refusal_without_asking_the_token(
    self, acme: Company, fakes: Fakes, detail: Fake, status: int, code: int, reason: str
  ) -> None:
    await acme.seed("1", "2")
    detail.answer = refused_by_fortnox(status, code)
    summary = await acme.run()
    assert (summary["companiesBlocked"], summary["failed"]) == (1, 0)
    assert len(detail.calls) == 1
    assert (await acme.work()).block_reason == reason
    assert fakes.fetch_company_info_direct.calls == []

  async def test_keeps_a_temporary_error_retryable_with_the_providers_longer_delay(self, acme: Company, fakes: Fakes) -> None:
    await acme.seed("1")
    fakes.resolve_consent.answer = ProviderCallError("PROVIDER_RATE_LIMITED", "fortnox", "limited", retry_after_seconds=7200)
    assert (await acme.run())["companiesBlocked"] == 0
    assert await acme.waits(7200)

  async def test_does_not_impose_an_obsolete_delay_when_newer_credentials_won(self, acme: Company, fakes: Fakes) -> None:
    await acme.seed("1")
    fakes.resolve_consent.answer = expired(uuid4())
    assert (await acme.run())["companiesBlocked"] == 0
    assert await acme.waits(0)


class TestAProviderThatRefusesTheConnection:
  """B11: a refusal waits a day; what the next run can mend waits an hour."""

  @pytest.mark.parametrize("body", ["", '{"error":"price_plan_feature_required"}'])
  @pytest.mark.parametrize("provider", ["visma", "bokio"])
  async def test_asks_again_after_a_day_after_a_403(self, acme: Company, page: Fake, provider: str, body: str) -> None:
    await acme.seed("1", provider=provider, mapped=False, listed=False)
    page.answer = ProviderApiError(f"{provider} API error: 403 Forbidden", 403, body)
    summary = await acme.run()
    assert (summary["companiesFailed"], summary["companiesBlocked"]) == (1, 0)
    assert await acme.waits(86_400)

  async def test_waits_a_day_on_a_grant_the_refresh_was_refused_too(self, acme: Company, fakes: Fakes) -> None:
    await acme.seed("1", provider="visma", mapped=False, listed=False)
    fakes.resolve_consent.answer = ProviderCallError("PROVIDER_AUTH_EXPIRED", "visma", "refresh refused")
    await acme.run()
    assert await acme.waits(86_400)

  @pytest.mark.parametrize("provider", ["visma", "fortnox"])
  async def test_keeps_the_hour_for_a_token_that_aged_out_mid_run(self, acme: Company, fakes: Fakes, page: Fake, provider: str) -> None:
    await acme.seed("1", provider=provider, mapped=False, listed=False)
    page.answer = FortnoxApiError("401 Unauthorized", 401) if provider == "fortnox" else ProviderApiError("401 Unauthorized", 401)
    await acme.run()
    assert await acme.waits(3600)
    assert fakes.fetch_company_info_direct.calls == []


class TestAnOpaqueFortnox403IsReadAgainstTheToken:
  """#51."""

  OPAQUE = FortnoxApiError("Fortnox API error: 403 Forbidden", 403, "Du saknar behörighet för GET-anrop mot /3/invoices")
  UNDER_400 = refused_by_fortnox(400, 2001538, "Saknar behörighet för kundregister.")

  async def test_records_the_block_when_the_token_still_answers(self, acme: Company, fakes: Fakes, detail: Fake) -> None:
    await acme.seed("1")
    detail.answer = self.OPAQUE
    fakes.fetch_company_info_direct.answer = {"companyName": "Synthetic company"}
    summary = await acme.run()
    assert (summary["companiesBlocked"], summary["companiesFailed"]) == (1, 1)
    assert fakes.fetch_company_info_direct.args == [("fortnox", "synthetic-token", "synthetic-account")]
    work = await acme.work()
    assert (work.block_reason, work.blocked_revision) == ("PROVIDER_RESOURCE_FORBIDDEN", acme.revision)

  @pytest.mark.parametrize("answer", [FortnoxApiError("Fortnox API error: 401 Unauthorized", 401), None])
  async def test_waits_a_day_when_the_token_answers_nothing(self, acme: Company, fakes: Fakes, detail: Fake, answer: Any) -> None:
    await acme.seed("1")
    detail.answer = self.OPAQUE
    fakes.fetch_company_info_direct.answer = answer
    await acme.run()
    assert await acme.waits(86_400)

  async def test_asks_nothing_when_no_block_could_be_recorded(self, acme: Company, fakes: Fakes, detail: Fake) -> None:
    await acme.seed("1")
    acme.connect(credentialRevision=None)
    detail.answer = self.OPAQUE
    await acme.run()
    assert fakes.fetch_company_info_direct.calls == []
    assert await acme.waits(86_400)

  async def test_waits_a_day_on_a_register_refused_under_a_400(self, acme: Company, page: Fake) -> None:
    await acme.seed("1", mapped=False, listed=False)
    page.answer = self.UNDER_400
    await acme.run()
    assert await acme.waits(86_400)

  async def test_stops_the_company_on_a_detail_refused_under_a_400(self, acme: Company, detail: Fake) -> None:
    await acme.seed("1", "2")
    detail.answer = self.UNDER_400
    summary = await acme.run()
    assert (summary["companiesFailed"], summary["failed"], len(detail.calls)) == (1, 0, 1)
    assert await acme.waits(86_400)

  async def test_keeps_a_rate_limit_retryable_with_its_retry_after(self, acme: Company, fakes: Fakes, detail: Fake) -> None:
    await acme.seed("1", "2")
    detail.answer = FortnoxApiError("Fortnox API error: 429 Too Many Requests", 429, retry_after_ms=7_200_000)
    await acme.run()
    assert len(detail.calls) == 1
    assert fakes.fetch_company_info_direct.calls == []
    assert await acme.waits(7200)
