"""Port of src/lib/payments/orders/__tests__/verification-sweep.test.ts (4): the daily verification sweep refreshes the records nobody asked
about for a day, skips companies whose door is closed, counts the ones whose renewal is due, and never asks a bank twice in a run."""

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.companies import capabilities
from api.models.user import User
from api.tests.banking.ingest_world import IngestLog
from api.tests.banking.payment_provider_fake import Provider, provider_error
from api.tests.banking.payment_sync_world import Budget, no_banks
from api.tests.fixtures.pg import insert_company
from api.transactions.payments import order_verification_sweep
from api.transactions.payments.initiation_provider import register_payment_initiation_provider
from api.transactions.payments.order_verification_sweep import VERIFICATION_SWEEP_AFTER, VERIFICATION_SWEEP_LIMIT, sweep_payment_verifications
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 10, 13, 10, tzinfo=UTC)
VALID = {"status": "valid", "validUntil": "2027-10-03"}


def answer(considered: int, refreshed: int, renewal_due: int = 0, *, door: int = 0, number: int = 0, deferred: int = 0, errors: int = 0) -> dict[str, Any]:
  return {
    "considered": considered,
    "refreshed": refreshed,
    "renewalDue": renewal_due,
    "skipped": {"doorClosed": door, "noOrgNumber": number},
    "deferred": deferred,
    "errors": errors,
  }


@pytest.fixture(autouse=True)
def _no_banks() -> Iterator[None]:
  yield from no_banks()


class SweepWorld:
  def __init__(self, session: AsyncSession, user: User) -> None:
    self.session, self.user, self.log = session, user, IngestLog([])
    self.closed: set[UUID] = set()

  def sessions(self) -> Any:
    @asynccontextmanager
    async def one() -> AsyncIterator[AsyncSession]:
      yield self.session

    return one()

  async def company(self, age: timedelta | None, org_number: str | None = "5560160680") -> UUID:
    """A company with a record on file, last answered about `age` before NOW."""
    company = await insert_company(self.session, self.user.id)
    await self.session.execute(text("UPDATE companies SET org_number = :o WHERE id = :c"), {"o": org_number, "c": company})
    await self.session.execute(
      text("INSERT INTO company_payment_verifications (company_id, status, valid_until, checked_at) VALUES (:c, 'valid', '2027-10-03', :at)"),
      {"c": company, "at": NOW - age if age is not None else None},
    )
    return company

  async def record(self, company: UUID) -> tuple[Any, ...]:
    row = await self.session.execute(text("SELECT status, valid_until, checked_at FROM company_payment_verifications WHERE company_id = :c"), {"c": company})
    return tuple(row.one())

  async def sweep(self, *budget: Any) -> dict[str, Any]:
    return await sweep_payment_verifications(self.sessions, self.log, NOW, *budget)


@pytest_asyncio.fixture
async def world(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> SweepWorld:
  world = SweepWorld(session, user)

  async def has_capability(_session: Any, company_id: Any, *_: Any, **__: Any) -> bool:
    return company_id not in world.closed

  monkeypatch.setattr(capabilities, "has_capability", has_capability)
  return world


def provider(answers: Any) -> Provider:
  registered = Provider(get_company_verification=answers)
  register_payment_initiation_provider(registered)
  return registered


def asked(bank: Provider) -> list[UUID]:
  return [args[0]["companyId"] for args in bank.asked("get_company_verification")]


class TestSweepPaymentVerifications:
  async def test_is_a_truthful_no_op_without_a_payments_provider(self, world: SweepWorld) -> None:
    company = await world.company(timedelta(days=2))
    before = await world.record(company)
    assert await world.sweep() == {**answer(0, 0), "noProvider": True}
    assert await world.record(company) == before

  async def test_refreshes_the_records_older_than_a_day_oldest_first_and_bounded_and_counts_the_renewals_now_due(
    self, world: SweepWorld, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    assert (VERIFICATION_SWEEP_AFTER, VERIFICATION_SWEEP_LIMIT) == (timedelta(days=1), 50)
    monkeypatch.setattr(order_verification_sweep, "VERIFICATION_SWEEP_LIMIT", 3)
    newest = await world.company(timedelta(days=1, minutes=1))
    old, never, oldest = await world.company(timedelta(days=2)), await world.company(None), await world.company(timedelta(days=3))
    today = await world.company(timedelta(hours=23, minutes=59))

    async def state(party: dict[str, Any]) -> dict[str, Any]:
      # 19 days left: expiring.
      return {"status": "valid", "validUntil": "2026-11-01"} if party["companyId"] == old else VALID

    bank = provider(state)
    assert await world.sweep() == answer(3, 3, 1)
    assert asked(bank) == [never, oldest, old]
    assert await world.record(old) == ("valid", date(2026, 11, 1), NOW)
    assert await world.record(oldest) == ("valid", date(2027, 10, 3), NOW)
    assert (await world.record(newest))[2] == NOW - timedelta(days=1, minutes=1)
    # The next run takes the one left, and no record asked about today.
    assert await world.sweep() == answer(1, 1)
    assert asked(bank)[3:] == [newest]
    assert (await world.record(today))[2] == NOW - timedelta(hours=23, minutes=59)

  async def test_skips_a_closed_door_and_a_company_without_an_organisationsnummer_and_keeps_going_past_a_provider_failure(self, world: SweepWorld) -> None:
    closed, numberless = await world.company(timedelta(days=5)), await world.company(timedelta(days=4), org_number=None)
    failing, lapsed = await world.company(timedelta(days=3)), await world.company(timedelta(days=2))
    world.closed.add(closed)
    bank = provider([provider_error("down", "TIMEOUT", True, 504), {"status": "invalid", "validUntil": "2026-09-01"}])

    assert await world.sweep() == answer(4, 1, 1, door=1, number=1, errors=1)

    assert asked(bank) == [failing, lapsed]
    [line] = [line for line in world.log.lines if line["level"] == "warn"]
    assert (line["companyId"], line["code"]) == (str(failing), "TIMEOUT")
    # The lapsed company's record now reads expired: the worklist row shows from the next read. The others keep their last answer.
    assert await world.record(lapsed) == ("invalid", date(2026, 9, 1), NOW)
    assert [(await world.record(c))[2] for c in (closed, numberless, failing)] == [NOW - timedelta(days=d) for d in (5, 4, 3)]

  async def test_asks_the_run_budget_before_each_provider_call_and_leaves_the_rest_for_the_next_run(self, world: SweepWorld) -> None:
    first, *_ = [await world.company(timedelta(days=days)) for days in (4, 3, 2)]
    bank = provider(VALID)
    assert await world.sweep(Budget(True, False)) == answer(1, 1, deferred=2)
    assert asked(bank) == [first]
