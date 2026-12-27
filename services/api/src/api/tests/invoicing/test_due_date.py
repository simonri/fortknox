"""Port of src/lib/invoices/__tests__/due-date.test.ts (10 cases, invoicing.api.23)."""

import time
from collections.abc import Iterator
from uuid import UUID

import pytest
from api.common.dates import invoice_due_date
from api.invoices.due_date import invoice_terms_for, load_invoice_terms
from api.models.user import User
from api.tests.banking.session_sharing_world import failing_reads
from api.tests.invoicing.conftest import upsert_settings
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession


class TestInvoiceDueDate:
  @pytest.fixture(params=["UTC", "Europe/Stockholm", "America/New_York"])
  def _zone(self, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    with monkeypatch.context() as patch:
      patch.setenv("TZ", request.param)
      time.tzset()
      yield
    time.tzset()

  def test_is_the_invoice_date_plus_the_terms_in_calendar_days(self) -> None:
    assert invoice_due_date("2026-10-02", 0) == "2026-10-02"
    assert invoice_due_date("2026-10-02", 14) == "2026-10-16"
    assert invoice_due_date("2026-12-15", 30) == "2027-01-14"
    assert invoice_due_date("2028-02-28", 1) == "2028-02-29"

  @pytest.mark.usefixtures("_zone")
  def test_counts_across_the_spring_clock_change_in_every_zone(self) -> None:
    assert invoice_due_date("2026-02-28", 30) == "2026-03-30"
    assert invoice_due_date("2026-03-28", 1) == "2026-03-29"
    assert invoice_due_date("2026-03-28", 2) == "2026-03-30"


class TestInvoiceTermsFor:
  def test_takes_the_customer_first_0_included_betalning_direkt_is_a_term(self) -> None:
    assert (invoice_terms_for(14, 10), invoice_terms_for(0, 10)) == (14, 0)

  def test_then_the_company_default_then_30(self) -> None:
    assert (invoice_terms_for(None, 10), invoice_terms_for(None, None)) == (10, 30)

  def test_a_company_default_of_0_is_not_a_setting(self) -> None:
    assert invoice_terms_for(None, 0) == 30

  def test_anything_but_whole_days_falls_through(self) -> None:
    assert (invoice_terms_for(1.5, 10), invoice_terms_for(-1, 10), invoice_terms_for(None, 2.5)) == (10, 10, 30)


@pytest.mark.asyncio
class TestLoadInvoiceTerms:
  async def test_reads_nothing_when_the_card_has_terms(self, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    with failing_reads(session, monkeypatch, "company_settings"):
      assert await load_invoice_terms(session, company, 0) == 0

  async def test_reads_the_company_default_when_it_has_none(self, session: AsyncSession, company: UUID, user: User) -> None:
    await upsert_settings(session, company, user.id, invoice_default_days=10)
    assert await load_invoice_terms(session, company, None) == 10

  async def test_a_missing_settings_row_is_an_answer_30(self, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
    assert await load_invoice_terms(session, company, None) == 30

  async def test_a_failed_read_raises_instead_of_dating_the_receivable_on_30_days(
    self, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    with failing_reads(session, monkeypatch, "company_settings"), pytest.raises(DBAPIError):
      await load_invoice_terms(session, company, None)
