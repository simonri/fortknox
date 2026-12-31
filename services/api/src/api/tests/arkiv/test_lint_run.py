"""Port of src/lib/arkiv/lint/__tests__/run.test.ts over real findings, facts and books."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.arkiv.lint.run import compute_autonomy, lint_companies, lint_company
from api.bookkeeping.engine import reverse_entry
from api.tests.arkiv.books import Books
from api.tests.arkiv.conftest import break_table, insert, insert_agreement, insert_fact, insert_party
from api.tests.documents.conftest import insert_classification, insert_doc, row, rows
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, seed_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
TODAY = "2026-09-15"


async def finding(session: AsyncSession, tenant: Seeded, key: str, status: str, **columns: Any) -> UUID:
  row = {"kind": key.split(":")[0], "key": key, "severity": "info", "subject_kind": "company", "detail": {}, "status": status, **columns}
  return await insert(session, "arkiv_findings", company_id=tenant.company_id, last_seen_at="2026-09-01T00:00:00Z", **row)


async def findings(session: AsyncSession, tenant: Seeded) -> dict[str, dict[str, Any]]:
  found = await rows(session, "SELECT *, last_seen_at > '2026-09-02' AS seen FROM arkiv_findings WHERE company_id = :c", c=tenant.company_id)
  return {f["key"]: f for f in found}


async def job(session: AsyncSession, tenant: Seeded, document_id: UUID, kind: str, attempts: int, last_error: str) -> None:
  await insert(
    session,
    "document_jobs",
    company_id=tenant.company_id,
    document_id=document_id,
    kind=kind,
    status="failed",
    attempts=attempts,
    max_attempts=5,
    last_error=last_error,
  )


class TestLintCompany:
  async def test_files_a_new_finding_refreshes_one_still_true_reopens_a_resolved_one_and_closes_what_went_away(
    self, session: AsyncSession, tenant: Seeded
  ) -> None:
    source = await insert_doc(session, tenant)
    await insert_fact(session, tenant, "vat_period", "helt beskattningsår", source_document_id=source, sources=[{"page": 1}])
    await insert_fact(session, tenant, "vat_method", "kontantmetoden", rank="deprecated", deprecation_reason="fel")
    await insert(session, "company_settings", company_id=tenant.company_id, user_id=tenant.user_id, moms_period="quarterly", accounting_method="accrual")
    party = await insert_party(session, tenant, "Lokalen")
    rental = await insert_agreement(session, tenant, source, ends_on="2026-10-01", counterparty_party_id=party)
    loan = await insert_agreement(session, tenant, await insert_doc(session, tenant), kind="loan", title="Lån", counterparty_name="Almi")
    # An agreement a person registered by hand is not the archive's finding.
    await insert_agreement(session, tenant, None, kind="loan", title="Handskrivet", origin="manual")
    stuck = await insert_doc(session, tenant, file_name="scan.pdf")
    await job(session, tenant, stuck, "read", 5, "boom")
    before = {
      "settings_mismatch:moms_period": await finding(session, tenant, "settings_mismatch:moms_period", "open"),
      f"agreement_ending:{rental}": await finding(
        session, tenant, f"agreement_ending:{rental}", "resolved", resolution="applied", resolved_at="2026-09-01T00:00:00Z", resolved_by_user_id=tenant.user_id
      ),
      "duplicate_document:gone": await finding(session, tenant, "duplicate_document:gone", "open"),
      f"agreement_no_counterparty:{loan}": await finding(session, tenant, f"agreement_no_counterparty:{loan}", "dismissed", resolution="dismissed"),
    }

    assert await lint_company(session, tenant.company_id, TODAY) == {"findings": 4, "opened": 2, "closed": 1, "autonomy": 0}

    after = await findings(session, tenant)
    assert {key: after[key]["id"] for key in before} == before
    new = after[f"document_stuck:{stuck}"]
    assert (new["kind"], new["severity"], new["subject_kind"], new["subject_id"], new["status"]) == ("document_stuck", "warning", "document", stuck, "open")
    assert new["detail"] == {"file_name": "scan.pdf", "step": "read", "last_error": "boom"}
    settings = after["settings_mismatch:moms_period"]
    assert (settings["status"], settings["severity"], settings["seen"]) == ("open", "warning", True)
    assert (settings["detail"]["proposed"], settings["detail"]["source_document_id"], settings["detail"]["page"]) == ("yearly", str(source), 1)
    reopened = after[f"agreement_ending:{rental}"]
    assert [reopened[k] for k in ("status", "resolution", "resolved_at", "resolved_by_user_id")] == ["open", None, None, None]
    dismissed = after[f"agreement_no_counterparty:{loan}"]
    assert (dismissed["status"], dismissed["resolution"], dismissed["detail"]["counterparty_name"]) == ("dismissed", "dismissed", "Almi")
    gone = after["duplicate_document:gone"]
    assert (gone["status"], gone["resolution"], gone["resolved_at"] is not None, gone["seen"]) == ("resolved", "gone", True, False)

    # The next night says the same, and opens nothing.
    assert await lint_company(session, tenant.company_id, TODAY) == {"findings": 4, "opened": 0, "closed": 0, "autonomy": 0}

  async def test_ignores_a_failed_job_that_still_has_attempts_left(self, session: AsyncSession, tenant: Seeded) -> None:
    await job(session, tenant, await insert_doc(session, tenant), "extract", 2, "retry")
    assert await lint_company(session, tenant.company_id, TODAY) == {"findings": 0, "opened": 0, "closed": 0, "autonomy": 0}
    assert await findings(session, tenant) == {}

  async def test_pairs_only_admitted_documents_on_their_current_text(self, session: AsyncSession, tenant: Seeded) -> None:
    async def read(sha: str, *, admission_state: str = "admitted", is_current: bool = True) -> UUID:
      document = await insert_doc(session, tenant, admission_state=admission_state)
      await insert_classification(session, tenant, document, content_sha256=sha, is_current=is_current)
      return document

    pair = sorted([str(await read("a" * 64)), str(await read("a" * 64))])
    await read("a" * 64, admission_state="held")
    await read("a" * 64, is_current=False)
    await read("b" * 64)
    assert (await lint_company(session, tenant.company_id, TODAY))["findings"] == 1
    assert (await findings(session, tenant))["duplicate_document:" + "a" * 16]["detail"]["document_ids"] == pair

  async def test_throws_with_the_failing_step_when_a_read_fails(self, session: AsyncSession, tenant: Seeded) -> None:
    await break_table(session, "company_facts")
    with pytest.raises(Exception, match='facts fetch failed: relation "company_facts" does not exist'):
      await lint_company(session, tenant.company_id, TODAY)


class TestLintCompanies:
  async def test_a_company_that_fails_keeps_none_of_its_writes_and_stops_no_other(self, session: AsyncSession, tenant: Seeded) -> None:
    other = await seed_company(session)
    for company in (tenant, other):
      await job(session, company, await insert_doc(session, company), "read", 5, "boom")
    # Reached after the findings are filed: the first company's audited record breaks the autonomy write.
    await review(session, tenant, "receipt", {"audit": {"changed": False}})
    await break_table(session, "arkiv_autonomy")
    out = await lint_companies(session, [str(tenant.company_id), str(other.company_id)], TODAY)
    assert out[str(tenant.company_id)] == {"error": 'autonomy upsert failed: relation "arkiv_autonomy" does not exist'}
    assert out[str(other.company_id)] == {"findings": 1, "opened": 1, "closed": 0, "autonomy": 0}
    assert (await findings(session, tenant), len(await findings(session, other))) == ({}, 1)


async def review(session: AsyncSession, tenant: Seeded, schema_type: str, detail: dict[str, Any], at: str = "2026-09-01T10:00:00Z") -> None:
  agent = await insert(session, "agents", kind="software", name=f"arkiv.review.{uuid4()}", version="1")
  await insert(
    session,
    "activities",
    company_id=tenant.company_id,
    document_id=await insert_doc(session, tenant),
    agent_id=agent,
    kind="review",
    schema_type=schema_type,
    detail=detail,
    started_at=at,
    ended_at=at,
    outcome="settled",
  )


class TestComputeAutonomy:
  async def test_writes_one_level_per_schema_type_from_the_audits_of_the_window(self, session: AsyncSession, tenant: Seeded) -> None:
    for changed in [*[False] * 12, True]:
      await review(session, tenant, "agreement.loan", {"audit": {"field": "principal", "changed": changed}}, at="2026-06-17T00:00:00Z")
    await review(session, tenant, "receipt", {"fields": ["total_amount"]})
    # The day before the window of 90 days.
    await review(session, tenant, "agreement.loan", {"audit": {"field": "principal", "changed": True}}, at="2026-06-16T23:59:59Z")
    sql = "SELECT schema_type, level, audited, changed FROM arkiv_autonomy WHERE company_id = :c"
    for _ in range(2):
      assert await compute_autonomy(session, tenant.company_id, TODAY) == 1
      assert await rows(session, sql, c=tenant.company_id) == [{"schema_type": "agreement.loan", "level": 1, "audited": 13, "changed": 1}]


class TestLedgerEvidence:
  @pytest_asyncio.fixture
  async def books(self, session: AsyncSession, tenant: Seeded) -> Books:
    for year in (2024, 2025):
      await insert_fiscal_period(session, tenant.user_id, tenant.company_id, name=str(year), period_start=date(year, 1, 1), period_end=date(year, 12, 31))
    books = Books(session, tenant)
    for number in ("1930", "2359", "2840", "5010", "8410"):
      await books.account(number, f"Konto {number}")
    return books

  async def evidence(self, books: Books, today: str = "2026-10-01") -> dict[str, dict[str, Any]]:
    await lint_company(books.session, books.tenant.company_id, today)
    return {key: f["detail"]["evidence"] for key, f in (await findings(books.session, books.tenant)).items() if f["status"] == "open"}

  async def test_a_balance_counts_from_the_first_posting_and_a_cost_only_its_recent_months(self, books: Books) -> None:
    await books.entry("2024-02-01", {"1930": 500000, "2359": -500000})
    for day in ("2026-07-31", "2026-08-31", "2026-09-30"):
      await books.entry(day, {"5010": 12500, "1930": -12500})
    await books.entry("2025-03-31", {"5010": 9000, "1930": -9000})
    assert await self.evidence(books) == {
      "document_expected:loan": {"cost_months": 0, "cost_total": 0, "balance_months": 6, "accounts": ["2359"], "since": "2026-04-01"},
      "document_expected:rent": {"cost_months": 3, "cost_total": 37500, "balance_months": 0, "accounts": ["5010"], "since": "2026-04-01"},
    }

  async def test_a_storno_cancels_its_original(self, books: Books) -> None:
    entry = await books.entry("2026-03-01", {"1930": 500000, "2840": -500000})
    assert list(await self.evidence(books)) == ["document_expected:loan"]
    await reverse_entry(books.session, books.tenant.company_id, books.tenant.user_id, str(entry), "2026-03-01")
    reversed_entry = await row(books.session, "SELECT status FROM journal_entries WHERE id = :id", id=entry)
    assert reversed_entry == {"status": "reversed"}
    assert await self.evidence(books) == {}
