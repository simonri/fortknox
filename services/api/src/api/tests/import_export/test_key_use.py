"""Port of src/extensions/general/arcim-migration/lib/__tests__/key-use.test.ts (10 cases): crm#1476 / PH 219, "is the
Bokio key still used after the migration?" The connections list answers from what still reads with the key: an unfinished
migration job, the invoice-row pass, the Bokio supplier completion, the nightly top-up. The facts are read from real rows."""

from typing import Any
from uuid import UUID

import pytest
from api.accounts.ops import DbResult, attempt
from api.migration_providers import key_use
from api.migration_providers.key_use import ProviderKeyUseFacts, provider_key_use, read_provider_key_use_facts
from api.models.user import User
from api.tests.import_export.arcim import insert_bare_invoice, insert_consent, insert_row
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def facts(**overrides: Any) -> ProviderKeyUseFacts:
  given: dict[str, Any] = {
    "job_states": ["completed"],
    "imported_without_job": False,
    "invoices_awaiting_rows": False,
    "supplier_completion_consent_ids": frozenset(),
    "newest_consent_id": "consent-1",
  }
  return ProviderKeyUseFacts(**{**given, **overrides})


class TestProviderKeyUse:
  def test_idle_once_the_migration_completed_and_nothing_waits_on_the_source(self) -> None:
    assert provider_key_use("consent-1", facts()) == "idle"

  @pytest.mark.parametrize("state", ["queued", "running", "retry_wait", "needs_attention"])
  def test_in_use_while_a_job_is_queued_running_retrying_or_awaiting_review(self, state: str) -> None:
    assert provider_key_use("consent-1", facts(job_states=["completed", state])) == "migration"

  def test_in_use_before_any_migration_finished(self) -> None:
    assert provider_key_use("consent-1", facts(job_states=[])) == "migration"

  def test_a_migration_from_before_the_job_queue_is_finished_when_the_ledger_and_records_came_in(self) -> None:
    assert provider_key_use("consent-1", facts(job_states=[], imported_without_job=True)) == "idle"

  def test_the_newest_connection_is_in_use_while_an_imported_invoice_waits_for_its_rows(self) -> None:
    waiting = facts(invoices_awaiting_rows=True, newest_consent_id="consent-new")
    assert provider_key_use("consent-new", waiting) == "invoice_rows"
    # The row pass reads with the newest connection only.
    assert provider_key_use("consent-1", waiting) == "idle"

  def test_a_connection_enrolled_in_the_bokio_supplier_completion_is_in_use(self) -> None:
    assert provider_key_use("consent-1", facts(supplier_completion_consent_ids=frozenset({"consent-1"}))) == "supplier_rows"

  def test_the_connection_the_nightly_topup_is_on_for_is_in_use_and_only_that_one(self) -> None:
    on = facts(topup_consent_id="consent-1")
    assert provider_key_use("consent-1", on) == "topup"
    assert provider_key_use("consent-2", on) == "idle"


@pytest.mark.asyncio
class TestReadFacts:
  @staticmethod
  async def read(session: AsyncSession, company: UUID, imported_records: int = 3) -> ProviderKeyUseFacts:
    return await read_provider_key_use_facts(
      session, str(company), has_completed_sie_import=True, imported_records=imported_records, newest_consent_id="consent-1"
    )

  @staticmethod
  async def follow_ups(session: AsyncSession, company: UUID, user: User) -> str:
    """A completed job, an imported invoice without rows and an enrolment in the supplier completion."""
    consent = await insert_consent(session, company, provider="bokio")
    owner = {"company_id": company, "user_id": user.id, "account_key": "a"}
    await insert_row(
      session, "migration_jobs", **owner, consent_id=UUID(consent), provider="bokio", resources=["customers"], state="completed", phase="completed"
    )
    await insert_bare_invoice(session, company, user.id, "1001")
    await insert_row(session, "bokio_supplier_completion_work", **owner, consent_id=UUID(consent))
    return consent

  async def test_reads_the_three_follow_ups_for_this_company_only(self, session: AsyncSession, user: User, company: UUID) -> None:
    consent = await self.follow_ups(session, company, user)
    other = await make_company(session, user, active=False)
    assert await self.read(session, company) == ProviderKeyUseFacts(
      job_states=["completed"],
      imported_without_job=True,
      invoices_awaiting_rows=True,
      supplier_completion_consent_ids=frozenset({consent}),
      newest_consent_id="consent-1",
    )
    assert await self.read(session, other) == facts(job_states=[], imported_without_job=True)
    # An enrolment whose connection is gone keeps no key in use.
    await session.execute(text("UPDATE bokio_supplier_completion_work SET consent_id = NULL WHERE company_id = :c"), {"c": company})
    assert (await self.read(session, company)).supplier_completion_consent_ids == frozenset()

  @pytest.mark.parametrize(
    ("change", "waits"),
    [("status = 'draft', total = 0", False), ("status = 'draft'", True), ("document_type = 'proforma'", False)],
  )
  async def test_an_invoice_waits_under_the_row_passs_own_predicate(self, session: AsyncSession, user: User, company: UUID, change: str, waits: bool) -> None:
    """The TS asserted the filters of the query: an empty in-app draft and another document do not wait."""
    invoice = await insert_bare_invoice(session, company, user.id, "1001")
    await session.execute(text(f"UPDATE invoices SET {change} WHERE id = :id"), {"id": invoice})
    assert (await self.read(session, company)).invoices_awaiting_rows is waits

  async def test_needs_imported_records_not_only_a_ledger_to_call_a_jobless_migration_finished(self, session: AsyncSession, company: UUID) -> None:
    found = await self.read(session, company, imported_records=0)
    assert (found.imported_without_job, found.invoices_awaiting_rows) == (False, False)

  async def test_raises_on_a_failed_read_rather_than_calling_a_key_idle_that_may_not_be(
    self, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def failing(on: AsyncSession, statement: str, params: Any) -> DbResult:
      return await attempt(on, "SELECT 1 / 0" if "FROM invoices" in statement else statement, {} if "FROM invoices" in statement else params)

    monkeypatch.setattr(key_use, "attempt", failing)
    with pytest.raises(RuntimeError, match="PROVIDER_KEY_USE_READ_FAILED"):
      await self.read(session, company)
