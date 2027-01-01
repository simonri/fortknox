"""Port of src/lib/company/__tests__/settings-lock-date-event.test.ts (22 cases, new at f55bc8614): period.lock_date_changed.

update_company_settings emits it, awaited, after a save that really moved the stored lock date
(company_settings.bookkeeping_locked_through), on every door: the settings page ('app'), a direct v1 call ('api'), the
approval of a staged change ('approval') and the automatic lock ('auto_lock'), whose save replaces only the lock date
it read (expected_lock_date). The filed momsdeklaration periods a backward move reopens are worked out in the service,
so every door names them. The webhook payload carries the door, never the person.

The queued mock becomes a company_settings row in the test database; the filing record (vat's list_vat_filings) is
faked as Accounted mocked it, and the bus is subscribed to as the TS did. Gates:
- The webhook fan-out (events) is not ported yet (needs_stub).
- The catalogue case is behind_pin on public-events.ts until events.delta.02 closes it; the event's payload type is
  registered by the same chunk (api.events.types), so until then the service has nothing to emit to.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.common.logger import create_logger
from api.companies import settings_service
from api.events.bus import event_bus
from api.models.user import User
from api.operations.company_settings import SETTINGS_UPDATE_BOOKKEEPING_LOCK
from api.operations.types import OperationContext
from api.tests.port_manifest import behind_pin
from api.tests.tenancy.conftest import make_company
from api.vat import service as vat_service
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

needs_fan_out = pytest.mark.needs_stub("src/lib/webhooks/handler.ts:fanOutEvent (events.delta.02)")
CATALOGUE_AT_PIN = behind_pin("files", "src/lib/webhooks/public-events.ts", "period.lock_date_changed in the public catalogue (events.delta.02)")

# A filed 2026 Q2 momsdeklaration (april to june, filed in august).
FILED_Q2 = {
  "deadline_id": "dl-q2",
  "period_type": "quarterly",
  "year": 2026,
  "period": 2,
  "tax_period": "2026-Q2",
  "period_start": "2026-04-01",
  "period_end": "2026-06-30",
  "filed_on": "2026-08-12",
  "source": "manual",
  "reference": None,
}
REOPENED_Q2 = {"tax_period": "2026-Q2", "period_start": "2026-04-01", "period_end": "2026-06-30", "filed_on": "2026-08-12"}


def wire(payload: Any) -> dict[str, Any]:
  """An emitted payload as the webhook sees it."""
  payload = getattr(payload, "payload", payload)
  if hasattr(payload, "model_dump"):
    return payload.model_dump(mode="json", by_alias=True)
  return dict(payload)


class World:
  def __init__(self) -> None:
    self.filings: list[dict[str, Any]] | Exception = []
    self.filing_reads = 0
    self.emitted: list[dict[str, Any]] = []


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
  w = World()

  async def list_vat_filings(_session: AsyncSession, _company_id: UUID | str) -> list[dict[str, Any]]:
    w.filing_reads += 1
    if isinstance(w.filings, Exception):
      raise w.filings
    return w.filings

  async def on_lock(payload: Any, _session: Any = None) -> None:
    w.emitted.append(wire(payload))

  monkeypatch.setattr(vat_service, "list_vat_filings", list_vat_filings)
  try:
    unsubscribe = event_bus.on("period.lock_date_changed", on_lock)
  except ValueError:
    # The event type is not registered until settings-service.ts reaches the pin: nothing can be emitted yet.
    unsubscribe = None
  yield w
  if unsubscribe is not None:
    unsubscribe()


async def stored_company(session: AsyncSession, user: User, before: str | None) -> UUID:
  company_id = await make_company(session, user, name="Test AB")
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, user_id, company_name, entity_type, bookkeeping_locked_through)
      VALUES (:c, :u, 'Test AB', 'aktiebolag', :d)
    """),
    {"c": company_id, "u": user.id, "d": date.fromisoformat(before) if before else None},
  )
  return company_id


async def lock_date(session: AsyncSession, company_id: UUID) -> str | None:
  value = (await session.execute(text("SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = :c"), {"c": company_id})).scalar_one()
  return value.isoformat() if value is not None else None


async def save(session: AsyncSession, user: User, before: str | None, body: dict[str, Any], **options: Any) -> tuple[Any, UUID]:
  """One settings save through the service, as the settings page makes it unless `options` say otherwise."""
  company_id = await stored_company(session, user, before)
  kwargs: dict[str, Any] = {
    "admin_verified": True,
    "via": "app",
    "find_reopened_filed_vat_periods": vat_service.filed_vat_periods_reopened_by,
    **options,
  }
  outcome = await settings_service.update_company_settings(session, company_id, user.id, structlog.get_logger("test"), body, **kwargs)
  return outcome, company_id


async def refuse_lock_writes(session: AsyncSession) -> None:
  """The database refusing the lock date (a period lock trigger's P0001), for this test's transaction."""
  await session.execute(
    text("""
      CREATE FUNCTION pg_temp.refuse_lock() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN RAISE EXCEPTION 'refused' USING ERRCODE = 'P0001'; END $$
    """)
  )
  await session.execute(text("CREATE TRIGGER refuse_lock BEFORE UPDATE ON company_settings FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse_lock()"))


async def skip_lock_writes(session: AsyncSession) -> None:
  """Every UPDATE of company_settings matches no row (a BEFORE trigger returning NULL), for this test's transaction."""
  await session.execute(text("CREATE FUNCTION pg_temp.skip_write() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$"))
  await session.execute(text("CREATE TRIGGER skip_write BEFORE UPDATE ON company_settings FOR EACH ROW EXECUTE FUNCTION pg_temp.skip_write()"))


class TestWhenItFires:
  @CATALOGUE_AT_PIN
  async def test_is_in_the_public_webhook_catalogue(self) -> None:
    from api.webhooks.public_events import PUBLIC_WEBHOOK_EVENTS

    assert "period.lock_date_changed" in PUBLIC_WEBHOOK_EVENTS

  async def test_fires_forward_when_a_first_lock_date_is_set(self, session: AsyncSession, user: User, world: World) -> None:
    outcome, company_id = await save(session, user, None, {"bookkeeping_locked_through": "2026-09-30"})
    assert outcome.ok is True
    assert world.emitted == [
      {
        "previousLockDate": None,
        "lockDate": "2026-09-30",
        "direction": "forward",
        "via": "app",
        "reopenedFiledVatPeriods": [],
        "userId": str(user.id),
        "companyId": str(company_id),
      }
    ]
    assert world.filing_reads == 0

  async def test_fires_forward_when_the_lock_date_moves_later(self, session: AsyncSession, user: User, world: World) -> None:
    await save(session, user, "2026-06-30", {"bookkeeping_locked_through": "2026-07-31"})
    assert len(world.emitted) == 1
    assert {k: world.emitted[0][k] for k in ("previousLockDate", "lockDate", "direction")} == {
      "previousLockDate": "2026-06-30",
      "lockDate": "2026-07-31",
      "direction": "forward",
    }
    assert world.emitted[0]["reopenedFiledVatPeriods"] == []

  async def test_fires_backward_when_the_lock_date_moves_earlier_naming_the_filed_periods_it_reopened(
    self, session: AsyncSession, user: User, world: World
  ) -> None:
    world.filings = [FILED_Q2]
    outcome, _ = await save(session, user, "2026-06-30", {"bookkeeping_locked_through": "2026-04-30"})
    assert outcome.ok is True
    assert len(world.emitted) == 1
    assert world.emitted[0]["direction"] == "backward"
    assert world.emitted[0]["reopenedFiledVatPeriods"] == [REOPENED_Q2]
    assert [w["code"] for w in outcome.warnings] == ["BOOKKEEPING_LOCK_MOVED_BACKWARDS", "BOOKKEEPING_LOCK_REOPENED_FILED_VAT"]

  async def test_fires_backward_with_a_null_lock_date_when_the_lock_is_removed(self, session: AsyncSession, user: User, world: World) -> None:
    world.filings = [FILED_Q2]
    await save(session, user, "2026-06-30", {"bookkeeping_locked_through": None})
    assert len(world.emitted) == 1
    assert (world.emitted[0]["lockDate"], world.emitted[0]["direction"]) == (None, "backward")
    assert [p["tax_period"] for p in world.emitted[0]["reopenedFiledVatPeriods"]] == ["2026-Q2"]

  async def test_stays_silent_when_the_save_resends_the_stored_date(self, session: AsyncSession, user: User, world: World) -> None:
    outcome, _ = await save(session, user, "2026-06-30", {"bookkeeping_locked_through": "2026-06-30", "company_name": "Test AB"})
    assert outcome.ok is True
    assert world.emitted == []
    # No move back, so the filed periods are not read and cannot fail the save.
    assert world.filing_reads == 0

  async def test_stays_silent_when_the_save_does_not_touch_the_lock_date(self, session: AsyncSession, user: User, world: World) -> None:
    await save(session, user, "2026-06-30", {"company_name": "Test AB"})
    assert world.emitted == []

  async def test_stays_silent_on_a_dry_run_which_writes_nothing(self, session: AsyncSession, user: User, world: World) -> None:
    outcome, company_id = await save(session, user, "2026-06-30", {"bookkeeping_locked_through": "2026-07-31"}, dry_run=True)
    assert outcome.ok and outcome.dry_run
    assert await lock_date(session, company_id) == "2026-06-30"
    assert world.emitted == []

  async def test_stays_silent_when_the_update_fails(self, session: AsyncSession, user: User, world: World) -> None:
    await refuse_lock_writes(session)
    outcome, _ = await save(session, user, "2026-06-30", {"bookkeeping_locked_through": "2026-07-31"})
    assert outcome.ok is False
    assert world.emitted == []

  async def test_stays_silent_and_fails_closed_when_the_filed_periods_cannot_be_read(self, session: AsyncSession, user: User, world: World) -> None:
    world.filings = RuntimeError("deadlines unreadable")
    outcome, company_id = await save(session, user, "2026-06-30", {"bookkeeping_locked_through": "2026-04-30"})
    assert (outcome.ok, outcome.code) == (False, "UNKNOWN_ERROR")
    assert await lock_date(session, company_id) == "2026-06-30"
    assert world.emitted == []

  async def test_refuses_a_door_that_asks_before_reopening_a_filed_period_and_stays_silent(self, session: AsyncSession, user: User, world: World) -> None:
    world.filings = [FILED_Q2]
    outcome, company_id = await save(session, user, "2026-06-30", {"bookkeeping_locked_through": "2026-04-30"}, refuse_reopening_filed_vat=True, via="api")
    assert (outcome.ok, outcome.code) == (False, "BOOKKEEPING_LOCK_REOPENS_FILED_VAT")
    assert [p["tax_period"] for p in (outcome.details or {})["filed_periods"]] == ["2026-Q2"]
    assert await lock_date(session, company_id) == "2026-06-30"
    assert world.emitted == []


class TestViaNamesTheDoor:
  async def run_lock_operation(
    self, session: AsyncSession, user: User, body: dict[str, Any], *, before: str | None = None, pending_operation_id: UUID | None = None, dry_run: bool = False
  ) -> Any:
    """The v1 and MCP lock operation, as a direct call or as an approved staged change."""
    company_id = await stored_company(session, user, before)
    ctx = OperationContext(session=session, company_id=company_id, user_id=user.id, log=create_logger("test"), pending_operation_id=pending_operation_id)
    return await SETTINGS_UPDATE_BOOKKEEPING_LOCK.run(ctx, body, dry_run=dry_run)

  async def test_is_api_for_a_direct_v1_call(self, session: AsyncSession, user: User, world: World) -> None:
    assert (await self.run_lock_operation(session, user, {"bookkeeping_locked_through": "2026-07-31"})).ok is True
    assert [e["via"] for e in world.emitted] == ["api"]

  async def test_is_approval_when_a_staged_change_is_approved(self, session: AsyncSession, user: User, world: World) -> None:
    outcome = await self.run_lock_operation(session, user, {"bookkeeping_locked_through": "2026-07-31"}, pending_operation_id=uuid4())
    assert outcome.ok is True
    assert [e["via"] for e in world.emitted] == ["approval"]

  async def test_keeps_the_dry_run_of_an_acknowledged_move_naming_the_reopened_periods_and_emits_nothing(
    self, session: AsyncSession, user: User, world: World
  ) -> None:
    world.filings = [FILED_Q2]
    body = {"bookkeeping_locked_through": "2026-04-30", "acknowledge_filed_vat_periods": True}
    outcome = await self.run_lock_operation(session, user, body, before="2026-06-30", dry_run=True)
    assert outcome.ok and outcome.dry_run
    assert "2026-Q2" in outcome.preview["reopened_filed_vat_periods"]
    assert world.emitted == []

  async def test_is_what_the_settings_page_passes(self, session: AsyncSession, user: User, world: World) -> None:
    await save(session, user, None, {"bookkeeping_locked_through": "2026-09-30"}, via="app")
    assert [e["via"] for e in world.emitted] == ["app"]

  async def test_is_auto_lock_for_the_automatic_lock(self, session: AsyncSession, user: User, world: World) -> None:
    await save(session, user, "2026-06-30", {"bookkeeping_locked_through": "2026-09-30"}, via="auto_lock", expected_lock_date="2026-06-30")
    assert [(e["via"], e["direction"]) for e in world.emitted] == [("auto_lock", "forward")]


class TestExpectedLockDate:
  """The save replaces only the lock date its caller read. The TS asserted the UPDATE's filters; here the row is
  read back."""

  @pytest.mark.parametrize("before", [None, "2026-06-30"], ids=["no lock date", "a lock date"])
  async def test_writes_while_the_read_lock_date_is_still_stored(self, session: AsyncSession, user: User, world: World, before: str | None) -> None:
    outcome, company_id = await save(session, user, before, {"bookkeeping_locked_through": "2026-09-30"}, expected_lock_date=before)
    assert outcome.ok is True
    assert await lock_date(session, company_id) == "2026-09-30"
    assert len(world.emitted) == 1

  @pytest.mark.parametrize("stored_now", ["2026-10-31", "2026-03-31"], ids=["a later one, which this save would move back", "an earlier one"])
  async def test_writes_nothing_when_another_lock_date_is_stored_by_now(self, session: AsyncSession, user: User, world: World, stored_now: str) -> None:
    outcome, company_id = await save(session, user, stored_now, {"bookkeeping_locked_through": "2026-09-30"}, expected_lock_date=None)
    assert (outcome.ok, outcome.code) == (False, "CONFLICT")
    assert await lock_date(session, company_id) == stored_now
    assert world.emitted == []
    assert world.filing_reads == 0

  async def test_answers_the_same_on_a_dry_run(self, session: AsyncSession, user: User, world: World) -> None:
    outcome, _ = await save(session, user, "2026-10-31", {"bookkeeping_locked_through": "2026-09-30"}, expected_lock_date=None, dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "CONFLICT")

  async def test_writes_nothing_when_the_lock_date_changes_between_the_read_and_the_write(self, session: AsyncSession, user: User, world: World) -> None:
    # The UPDATE matches no row by the time it runs (the TS answered PGRST116 to it).
    await skip_lock_writes(session)
    outcome, company_id = await save(session, user, "2026-06-30", {"bookkeeping_locked_through": "2026-09-30"}, expected_lock_date="2026-06-30")
    assert (outcome.ok, outcome.code) == (False, "CONFLICT")
    assert await lock_date(session, company_id) == "2026-06-30"
    assert world.emitted == []

  async def test_leaves_a_save_without_it_as_it_was_and_a_missing_row_is_still_not_found(self, session: AsyncSession, user: User, world: World) -> None:
    outcome, company_id = await save(session, user, "2026-06-30", {"bookkeeping_locked_through": "2026-09-30"})
    assert outcome.ok is True
    assert await lock_date(session, company_id) == "2026-09-30"
    await skip_lock_writes(session)
    outcome, _ = await save(session, user, "2026-06-30", {"bookkeeping_locked_through": "2026-04-30"})
    assert (outcome.ok, outcome.code) == (False, "NOT_FOUND")


class TestTheDeliveredPayload:
  @needs_fan_out
  async def test_carries_the_door_and_the_dates_never_the_user_id(self, session: AsyncSession, user: User, world: World) -> None:
    world.filings = [FILED_Q2]
    _, company_id = await save(session, user, "2026-06-30", {"bookkeeping_locked_through": None})
    assert len(world.emitted) == 1
    from api.webhooks import handler  # type: ignore[attr-defined]

    rows = await handler.fan_out_event(session, "period.lock_date_changed", world.emitted[0])  # type: ignore[attr-defined]
    assert len(rows) == 1
    assert rows[0]["event_type"] == "period.lock_date_changed"
    assert rows[0]["payload"] == {
      "previousLockDate": "2026-06-30",
      "lockDate": None,
      "direction": "backward",
      "via": "app",
      "reopenedFiledVatPeriods": [REOPENED_Q2],
      "companyId": str(company_id),
    }
    assert str(user.id) not in str(rows[0]["payload"])
