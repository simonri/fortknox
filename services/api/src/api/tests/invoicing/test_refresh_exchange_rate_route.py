"""Port of src/app/api/invoices/[id]/refresh-exchange-rate/__tests__/route.test.ts (16): POST
/invoices/{id}/refresh-exchange-rate.

The TS recorded the Supabase calls on a mock and mocked fetchExchangeRate and resolvePeriodStatusForDate. Here the
invoice, the journal entries and the sandbox flag are rows; Riksbanken and the period status stay faked as the TS
mocked them, and "only the SEK columns are rewritten" is asserted on the row itself. The two races are reproduced
inside the rate fetch, which runs after the booking guard: a concurrent booking stamps journal_entry_id (the update
matches nothing), or commits an entry that references the invoice (the post-update recheck reverts).
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.bookkeeping import period_service
from api.bookkeeping.period_service import PeriodStatusForDate
from api.currency import riksbanken
from api.models.user import User
from api.tests.invoicing.conftest import insert_draft_entry, insert_invoice, invoice_row, upsert_settings
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INVOICE_ID = UUID("11111111-2222-4333-8444-555555555555")

SENT_EUR = {
  "id": INVOICE_ID,
  "status": "sent",
  "invoice_number": "F-2026001",
  "currency": "EUR",
  "invoice_date": date(2026, 6, 15),
  "delivery_date": None,
  "subtotal": Decimal(1000),
  "vat_amount": Decimal(0),
  "total": Decimal(1000),
  "vat_rate": Decimal(0),
  "vat_treatment": "export",
  "subtotal_sek": None,
  "vat_amount_sek": None,
  "total_sek": None,
  "exchange_rate": None,
  "exchange_rate_date": None,
  "journal_entry_id": None,
}


class Fakes:
  def __init__(self) -> None:
    self.rate: dict[str, Any] | None = {"currency": "EUR", "rate": Decimal("11.5"), "date": "2026-06-15"}
    self.period = PeriodStatusForDate(period_id="fp-1", status="open", lock_date=None)
    self.fetches: list[tuple[Any, ...]] = []
    self.period_calls: list[tuple[Any, ...]] = []
    self.during_fetch: Any = None


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
  f = Fakes()

  async def fetch(currency: str, day: str | None = None, session: AsyncSession | None = None) -> Any:
    f.fetches.append((currency, day, session))
    if f.during_fetch is not None:
      await f.during_fetch(session)
    return f.rate

  async def period(session: AsyncSession, company_id: Any, day: str) -> PeriodStatusForDate:
    f.period_calls.append((company_id, day))
    return f.period

  monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fetch)
  monkeypatch.setattr(period_service, "resolve_period_status_for_date", period)
  return f


async def seed(session: AsyncSession, company: UUID, user: User, **overrides: Any) -> UUID:
  await upsert_settings(session, company, user.id, is_sandbox=False)
  return await insert_invoice(session, company, user.id, **{**SENT_EUR, **overrides})


def post(client: httpx.AsyncClient, invoice_id: Any = INVOICE_ID) -> Any:
  return client.post(f"/invoices/{invoice_id}/refresh-exchange-rate")


async def test_returns_401_when_not_authenticated(app: FastAPI, company: UUID, fakes: Fakes) -> None:
  res = await anonymous(app, "POST", f"/invoices/{INVOICE_ID}/refresh-exchange-rate")
  assert res.status_code == 401
  assert res.json() == {"error": "Unauthorized"}


async def test_returns_400_when_the_invoice_id_is_not_a_uuid(client: httpx.AsyncClient, company: UUID, fakes: Fakes, monkeypatch: pytest.MonkeyPatch) -> None:
  from api.onboarding import service as onboarding_service

  sandbox_checks: list[Any] = []
  monkeypatch.setattr(onboarding_service, "guard_sandbox", lambda *a: sandbox_checks.append(a))
  res = await post(client, "not-a-uuid")
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "VALIDATION_ERROR"
  # Rejected before any DB work, including the sandbox lookup.
  assert sandbox_checks == []


async def test_returns_404_when_the_invoice_does_not_exist_for_the_company(client: httpx.AsyncClient, company: UUID, fakes: Fakes) -> None:
  res = await post(client)
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "INVOICE_NOT_FOUND"


async def test_fills_in_the_taxable_event_rate_on_an_unbooked_sent_invoice_without_touching_its_currency_amounts(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
) -> None:
  await seed(session, company, user, remaining_amount=Decimal(1000))
  before = await invoice_row(session, INVOICE_ID)
  res = await post(client)
  assert res.status_code == 200
  assert res.json()["data"]["exchange_rate"] == 11.5

  # The rate is fetched for the invoice date (the taxable event here, since delivery_date is null) and WITH the
  # session, so the shared exchange_rates cache backs both the read-through and the 429 fallback.
  assert len(fakes.fetches) == 1
  currency, day, client_session = fakes.fetches[0]
  assert currency == "EUR"
  assert day == "2026-06-15"
  assert client_session is session

  after = await invoice_row(session, INVOICE_ID)
  assert after["exchange_rate"] == Decimal("11.5")
  assert after["exchange_rate_date"] == date(2026, 6, 15)
  assert (after["subtotal_sek"], after["vat_amount_sek"], after["total_sek"]) == (Decimal(11500), Decimal(0), Decimal(11500))
  # The debt stays denominated in the invoice currency.
  for column in ("subtotal", "vat_amount", "total", "remaining_amount", "currency"):
    assert after[column] == before[column]
  assert after["updated_at"] >= before["updated_at"]


async def test_uses_delivery_date_as_the_rate_date_when_it_differs_from_the_invoice_date(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
) -> None:
  await seed(session, company, user, delivery_date=date(2026, 5, 20))
  await post(client)
  assert fakes.fetches[0][1] == "2026-05-20"


async def test_refuses_a_booked_invoice_and_points_at_the_rattelse_tracks(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
) -> None:
  await seed(session, company, user)
  entry = await insert_draft_entry(session, company, user.id)
  await session.execute(text("UPDATE invoices SET journal_entry_id = :e WHERE id = :i"), {"e": entry, "i": INVOICE_ID})
  res = await post(client)
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "INVOICE_FX_REFRESH_BOOKED"
  # Nothing was fetched or written: the SEK amounts are in a verifikat.
  assert fakes.fetches == []
  assert (await invoice_row(session, INVOICE_ID))["exchange_rate"] is None


async def test_refuses_when_a_verifikat_references_the_invoice_even_though_journal_entry_id_is_null_legacy_rows(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
) -> None:
  await seed(session, company, user)
  entry = await insert_draft_entry(session, company, user.id, source_id=INVOICE_ID)
  res = await post(client)
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "INVOICE_FX_REFRESH_BOOKED"
  assert res.json()["error"]["details"]["journal_entry_id"] == str(entry)
  assert (await invoice_row(session, INVOICE_ID))["exchange_rate"] is None


async def test_refuses_when_the_fiscal_period_covering_the_invoice_date_is_locked(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
) -> None:
  fakes.period = PeriodStatusForDate(period_id="fp-1", status="locked", lock_date="2026-06-30")
  await seed(session, company, user)
  res = await post(client)
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "INVOICE_FX_REFRESH_PERIOD_LOCKED"
  assert fakes.period_calls == [(company, "2026-06-15")]
  assert fakes.fetches == []
  assert (await invoice_row(session, INVOICE_ID))["exchange_rate"] is None


async def test_refuses_fail_closed_when_the_period_lock_state_could_not_be_read(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
) -> None:
  fakes.period = PeriodStatusForDate(period_id=None, status="locked", lock_date=None, lookup_failed=True)
  await seed(session, company, user)
  res = await post(client)
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "INVOICE_FX_REFRESH_PERIOD_LOCKED"
  assert res.json()["error"]["details"]["lookup_failed"] is True


async def test_returns_502_and_writes_nothing_when_riksbanken_and_the_cache_both_fail(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
) -> None:
  fakes.rate = None
  await seed(session, company, user)
  res = await post(client)
  assert res.status_code == 502
  assert res.json()["error"]["code"] == "INVOICE_FX_REFRESH_RATE_UNAVAILABLE"
  # Never an invented rate: the invoice is left untouched and retryable.
  assert (await invoice_row(session, INVOICE_ID))["exchange_rate"] is None


async def test_is_a_no_op_for_a_sek_invoice(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes) -> None:
  await seed(session, company, user, currency="SEK")
  before = await invoice_row(session, INVOICE_ID)
  res = await post(client)
  assert res.status_code == 200
  assert fakes.fetches == []
  assert await invoice_row(session, INVOICE_ID) == before


async def test_writes_nothing_when_the_stored_rate_is_already_the_taxable_event_rate(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
) -> None:
  await seed(session, company, user, exchange_rate=Decimal("11.5"), exchange_rate_date=date(2026, 6, 15))
  before = await invoice_row(session, INVOICE_ID)
  res = await post(client)
  assert res.status_code == 200
  assert await invoice_row(session, INVOICE_ID) == before


async def test_reports_the_concurrent_booking_race_instead_of_silently_succeeding(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
) -> None:
  await seed(session, company, user)

  async def book_concurrently(s: AsyncSession) -> None:
    # The update matches 0 rows: journal_entry_id was set meanwhile.
    entry = await insert_draft_entry(s, company, user.id)
    await s.execute(text("UPDATE invoices SET journal_entry_id = :e WHERE id = :i"), {"e": entry, "i": INVOICE_ID})

  fakes.during_fetch = book_concurrently
  res = await post(client)
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "INVOICE_FX_REFRESH_BOOKED"
  assert res.json()["error"]["details"]["reason"] == "booked_concurrently"
  assert (await invoice_row(session, INVOICE_ID))["exchange_rate"] is None


async def test_reverts_the_update_with_the_prior_values_when_a_verifikat_appears_between_the_guard_and_the_write(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
) -> None:
  # TOCTOU: a booking flow that read the invoice at the OLD rate commits its journal entry AFTER the source_id guard
  # but BEFORE journal_entry_id is stamped on the invoice.
  await seed(
    session,
    company,
    user,
    exchange_rate=Decimal("11.2"),
    exchange_rate_date=date(2026, 6, 10),
    subtotal_sek=Decimal(11200),
    vat_amount_sek=Decimal(0),
    total_sek=Decimal(11200),
  )
  entries: list[UUID] = []

  async def commit_entry(s: AsyncSession) -> None:
    entries.append(await insert_draft_entry(s, company, user.id, source_id=INVOICE_ID))

  fakes.during_fetch = commit_entry
  res = await post(client)
  assert res.status_code == 409
  error = res.json()["error"]
  assert error["code"] == "INVOICE_FX_REFRESH_BOOKED"
  assert error["details"]["journal_entry_id"] == str(entries[0])
  assert error["details"]["reason"] == "booked_concurrently_reverted"
  # The revert restores exactly the values read before the update.
  row = await invoice_row(session, INVOICE_ID)
  assert (row["exchange_rate"], row["exchange_rate_date"]) == (Decimal("11.2"), date(2026, 6, 10))
  assert (row["subtotal_sek"], row["vat_amount_sek"], row["total_sek"]) == (Decimal(11200), Decimal(0), Decimal(11200))


async def test_the_revert_is_a_cas_on_the_values_this_request_wrote(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
  # The TS asserted the revert's filters (exchange_rate = 11.5 and exchange_rate_date = 2026-06-15): when a later
  # write already changed the rate, the revert matches nothing and that write wins.
  await seed(session, company, user, exchange_rate=Decimal("11.2"), exchange_rate_date=date(2026, 6, 10))
  from api.invoices import endpoints

  real = endpoints._entries_for_source
  calls = 0

  async def recheck(ctx: Any, invoice_id: str) -> list[dict[str, Any]]:
    nonlocal calls
    calls += 1
    if calls == 2:
      await session.execute(text("UPDATE invoices SET exchange_rate = 12, exchange_rate_date = '2026-06-16' WHERE id = :i"), {"i": INVOICE_ID})
      return [{"id": "je-race"}]
    return await real(ctx, invoice_id)

  monkeypatch.setattr(endpoints, "_entries_for_source", recheck)
  res = await post(client)
  assert res.status_code == 409
  row = await invoice_row(session, INVOICE_ID)
  assert (row["exchange_rate"], row["exchange_rate_date"]) == (Decimal(12), date(2026, 6, 16))


async def test_does_not_revert_when_the_post_update_recheck_finds_no_verifikat(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
) -> None:
  await seed(session, company, user)
  res = await post(client)
  assert res.status_code == 200
  assert (await invoice_row(session, INVOICE_ID))["exchange_rate"] == Decimal("11.5")


async def test_is_blocked_in_the_sandbox(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes) -> None:
  await upsert_settings(session, company, user.id, is_sandbox=True)
  res = await post(client)
  assert res.status_code == 403
  assert res.json()["sandbox_blocked"] is True
  assert fakes.fetches == []
