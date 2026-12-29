"""Port of src/extensions/general/arcim-migration/__tests__/status-route.test.ts (20): GET /status.

The TS filtered in-memory tables; here the rows are real. Only the top-up reader (another chunk's) and, where a case is
about the answer and not the read, the key-use facts and the replaced-copy count are replaced."""

from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.migration_providers import key_use, status_route
from api.migration_providers.key_use import ProviderKeyUseFacts
from api.models.user import User
from api.settings import settings
from api.tests.import_export.arcim import Fakes, context, insert_consent, insert_sie_import, insert_token, json_of, make_request
from api.tests.tenancy.conftest import make_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOT_UNDER_TEST = RuntimeError("not under test")


def ago(**span: float) -> datetime:
  return datetime.now(UTC) - timedelta(**span)


class Status:
  def __init__(self, session: AsyncSession, user: User, company: UUID, fakes: Fakes) -> None:
    self.session, self.user, self.company, self.fakes = session, user, company, fakes
    self.ctx = context(session, user_id=user.id, company_id=company)

  async def __call__(self) -> dict[str, Any]:
    response = await status_route.status(make_request("https://api.example.test/status"), self.ctx)
    assert response.status_code == 200, response.body
    body: dict[str, Any] = json_of(response)
    return body

  async def consent(self, provider: str = "fortnox", *, status: int = 1, created_at: datetime | None = None, company: UUID | None = None) -> str:
    return await insert_consent(self.session, company or self.company, provider=provider, status=status, created_at=created_at or ago(hours=2))

  async def sie(self, status: str = "completed", *, created_at: datetime | None = None, **values: Any) -> str:
    created_at = created_at or ago(hours=1)
    imported = {"imported_at": created_at} if status == "completed" else {}
    return await insert_sie_import(self.session, self.company, self.user.id, status=status, created_at=created_at, **{**imported, **values})


@pytest_asyncio.fixture
async def status(session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> Status:
  fakes = Fakes(monkeypatch)
  fakes.patch(status_route, "read_fortnox_topup")
  return Status(session, user, company, fakes)


class TestCompletedImport:
  async def test_found_behind_ten_newer_failed_rows(self, status: Status) -> None:
    year: dict[str, Any] = {"fiscal_year_start": date(2025, 1, 1), "fiscal_year_end": date(2025, 12, 31)}
    completed = await status.sie(created_at=ago(days=30), accounts_count=120, transactions_count=840, company_name="Bolaget AB", **year)
    failed = [await status.sie("failed", created_at=ago(days=i)) for i in range(1, 11)]
    body = await status()
    assert body["hasCompletedSieImport"] is True
    latest = body["latestCompletedSieImport"]
    assert (latest["id"], latest["fiscal_year_start"], latest["accounts_count"], latest["transactions_count"]) == (completed, "2025-01-01", 120, 840)
    # The display history is still the ten newest rows of any status.
    assert [row["id"] for row in body["sieImports"]] == failed

  async def test_false_for_a_company_that_never_completed_one(self, status: Status) -> None:
    await status.sie("failed")
    other = await make_company(status.session, status.user, active=False)
    await insert_sie_import(status.session, other, status.user.id)
    body = await status()
    assert (body["hasCompletedSieImport"], body["latestCompletedSieImport"], len(body["sieImports"])) == (False, None, 1)

  async def test_an_import_being_undone_is_not_in_place(self, status: Status) -> None:
    await status.sie(job_state="undoing", job_phase="undo")
    assert (await status())["hasCompletedSieImport"] is False


class TestUnfinishedConnect:
  async def test_reports_a_tokenless_attempt_older_than_30_minutes(self, status: Status) -> None:
    started = ago(hours=2)
    await status.consent(status=0, created_at=started)
    other = await make_company(status.session, status.user, active=False)
    await status.consent("visma", status=0, created_at=ago(minutes=40), company=other)
    # A completed import BEFORE the attempt does not mean the customer moved on.
    await status.sie(created_at=ago(hours=10))
    unfinished = (await status())["unfinishedConnect"]
    assert unfinished["provider"] == "fortnox"
    assert datetime.fromisoformat(unfinished["startedAt"]) == started

  async def test_null_when_the_attempt_has_a_token(self, status: Status) -> None:
    await insert_token(status.session, await status.consent(status=0))
    assert (await status())["unfinishedConnect"] is None

  async def test_null_when_an_import_completed_after_it(self, status: Status) -> None:
    await status.consent(status=0)
    await status.sie(created_at=ago(hours=1))
    assert (await status())["unfinishedConnect"] is None

  async def test_still_reported_when_the_import_after_it_is_being_undone(self, status: Status) -> None:
    await status.consent(status=0)
    await status.sie(created_at=ago(hours=1), job_state="undoing", job_phase="undo")
    assert (await status())["unfinishedConnect"]["provider"] == "fortnox"

  async def test_null_for_an_attempt_younger_than_30_minutes(self, status: Status) -> None:
    await status.consent(status=0, created_at=ago(minutes=10))
    assert (await status())["unfinishedConnect"] is None

  async def test_null_when_the_same_provider_is_already_connected(self, status: Status) -> None:
    await status.consent(status=0)
    await status.consent(status=1, created_at=ago(hours=10))
    assert (await status())["unfinishedConnect"] is None


class TestEnabledProviders:
  @pytest.mark.parametrize(("flag", "offered"), [("", False), ("true", True)])
  async def test_wint_is_named_only_with_the_launch_switch(self, status: Status, monkeypatch: pytest.MonkeyPatch, flag: str, offered: bool) -> None:
    monkeypatch.setattr(settings, "WINT_MIGRATION_ENABLED", flag)
    providers = (await status())["enabledProviders"]
    assert ("wint" in providers) is offered
    assert {"fortnox", "visma", "bokio", "bjornlunden", "briox"} <= set(providers)


STORED_RUN = {
  "provider": "fortnox",
  "startedAt": "2026-10-22T08:53:31Z",
  "updatedAt": "2026-10-22T09:20:11Z",
  "complete": True,
  "total": 3003,
  "scanned": 3003,
  "linked": 0,
  "skipped": 2971,
  "unmatched": 27,
  "failed": 0,
  "locked": 5,
  "lockedPeriods": ["2020/2021"],
  "unmatchedSamples": [],
  "unreachableSources": [],
  "nextCursor": None,
}


class TestLatestUnderlagRun:
  async def test_hands_the_stored_run_back_after_a_reload(self, status: Status) -> None:
    status.ctx.settings.stored["document_import_run"] = STORED_RUN
    assert (await status())["latestDocumentImport"] == {**STORED_RUN, "stalled": False, "continuesOnServer": False}

  @pytest.mark.parametrize("stored", [None, {"linked": 3}])
  async def test_null_before_any_run_and_for_a_value_that_is_not_one(self, status: Status, stored: Any) -> None:
    status.ctx.settings.stored["document_import_run"] = stored
    assert (await status())["latestDocumentImport"] is None

  def silent(self, status: Status) -> None:
    times = {"startedAt": ago(hours=25).isoformat(), "updatedAt": ago(hours=24).isoformat()}
    status.ctx.settings.stored["document_import_run"] = {**STORED_RUN, **times, "complete": False, "scanned": 2740, "nextCursor": "file-2740"}

  async def test_the_server_picks_a_silent_run_up_again(self, status: Status) -> None:
    self.silent(status)
    await status.consent(created_at=ago(hours=26))
    await status.sie(created_at=ago(hours=25.5))
    run = (await status())["latestDocumentImport"]
    assert (run["stalled"], run["continuesOnServer"]) == (True, True)

  async def test_not_after_a_newer_ledger_import_or_without_a_connection(self, status: Status) -> None:
    self.silent(status)
    assert (await status())["latestDocumentImport"]["continuesOnServer"] is False
    await status.consent(created_at=ago(hours=26))
    await status.sie(created_at=ago(hours=1))
    run = (await status())["latestDocumentImport"]
    assert (run["stalled"], run["continuesOnServer"]) == (True, False)


class TestKeyUse:
  async def test_tags_the_connection_the_row_pass_reads_with(self, status: Status) -> None:
    old = await status.consent("bokio", created_at=ago(days=50))
    new = await status.consent("bokio", created_at=ago(days=2))
    facts = ProviderKeyUseFacts(
      job_states=["completed"], imported_without_job=False, invoices_awaiting_rows=True, supplier_completion_consent_ids=frozenset(), newest_consent_id=new
    )
    read = status.fakes.patch(key_use, "read_provider_key_use_facts", facts)
    assert [(c["id"], c["keyUse"]) for c in (await status())["consents"]] == [(new, "invoice_rows"), (old, "idle")]
    assert read.calls == [((str(status.company),), {"has_completed_sie_import": False, "imported_records": 0, "newest_consent_id": new})]

  async def test_reads_the_facts_from_the_database(self, status: Status) -> None:
    await status.consent("bokio")
    assert (await status())["consents"][0]["keyUse"] == "migration"

  async def test_says_nothing_when_the_read_fails(self, status: Status) -> None:
    await status.consent("bokio")
    status.fakes.patch(key_use, "read_provider_key_use_facts", RuntimeError("PROVIDER_KEY_USE_READ_FAILED"))
    (consent,) = (await status())["consents"]
    assert set(consent) == {"id", "provider", "status", "companyName", "createdAt"}

  async def test_does_not_read_without_a_connection(self, status: Status) -> None:
    read = status.fakes.patch(key_use, "read_provider_key_use_facts", NOT_UNDER_TEST)
    await status()
    assert not read.calls


class TestTopup:
  async def test_only_an_enabled_topup_keeps_its_key_in_use(self, status: Status) -> None:
    consent_id = await status.consent("fortnox")
    facts = ProviderKeyUseFacts(
      job_states=["completed"], imported_without_job=False, invoices_awaiting_rows=False, supplier_completion_consent_ids=frozenset(), newest_consent_id=None
    )
    status.fakes.patch(key_use, "read_provider_key_use_facts", facts)
    for enabled, use in ((True, "topup"), (False, "idle")):
      view = {"consentId": consent_id, "enabled": enabled, "lastRun": None}
      status.fakes.read_fortnox_topup.answer = view
      body = await status()
      assert (body["fortnoxTopup"], body["consents"][0]["keyUse"]) == (view, use)

  async def test_a_failed_read_leaves_the_line_out(self, status: Status) -> None:
    await status.consent("fortnox")
    status.fakes.read_fortnox_topup.answer = NOT_UNDER_TEST
    assert (await status())["fortnoxTopup"] is None


class TestUnderlagOnReversedCopies:
  @pytest.mark.parametrize(("provider", "imported", "count"), [("fortnox", True, 12), ("bokio", False, 0), ("briox", True, 0)])
  async def test_asked_only_where_the_run_can_go(self, status: Status, provider: str, imported: bool, count: int) -> None:
    counted = status.fakes.patch(status_route, "count_underlag_on_replaced_copies", 12)
    await status.consent(provider)
    if imported:
      await status.sie()
    assert (await status())["underlagOnReplacedCopies"] == count
    assert counted.args == ([(str(status.company),)] if count else [])

  async def test_a_failed_count_answers_0(self, status: Status, monkeypatch: pytest.MonkeyPatch) -> None:
    await status.consent()
    await status.sie()
    status.fakes.patch(status_route.replaced_copy_underlag, "underlag_left_on_replaced_copies", NOT_UNDER_TEST)
    assert (await status())["underlagOnReplacedCopies"] == 0


@pytest.mark.usefixtures("company", "arcim_registered")
async def test_answers_over_http_with_every_reader_real(client: httpx.AsyncClient) -> None:
  body = (await client.get("/extensions/ext/arcim-migration/status")).json()
  assert body["entityCounts"] == {"customers": 0, "suppliers": 0, "invoices": 0}
  assert (body["consents"], body["sieImports"], body["fortnoxTopup"], body["underlagOnReplacedCopies"]) == ([], [], None, 0)
