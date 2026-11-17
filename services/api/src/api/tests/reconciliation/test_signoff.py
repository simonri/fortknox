"""src/lib/reconciliation/__tests__/signoff.test.ts. The account status (service.ts getAccountStatus) is replaced with the
status each TS case queued, as the TS did; the sign-off store runs on real account_reconciliations rows (the TS mocked
it), so "insertSignoff was called with" becomes the row the sign-off left, a queued latest sign-off is a real earlier
one, and the races are real: a unique-index collision on insert, an already-stamped row on reopen."""

import copy
from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.events.bus import event_bus
from api.reconciliation import accounts, signoff_store
from api.reconciliation.signoff import ReconciliationSignoffError, reopen_signoff, sign_off_account
from api.tests.fixtures.pg import Seeded, insert_fiscal_period
from api.tests.reconciliation.conftest import Recorder
from api.tests.reconciliation.rows import cash_account
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TODAY = "2026-08-23"
CASH = "11111111-1111-4111-8111-111111111111"
BANK = f"bank:{CASH}"


def status(**overrides: Any) -> dict[str, Any]:
  return {
    "account_key": "skattekonto",
    "kind": "skattekonto",
    "account_number": "1630",
    "currency": "SEK",
    "as_of": "2026-08-20T06:00:00Z",
    "stale": False,
    "external_balance": 1000,
    "ledger_balance": 1000,
    "difference": 0,
    "unexplained_difference": 0,
    "is_reconciled": True,
    "bridge": [],
    "counts": {"proposed": 0, "unmatched_external": 0, "unmatched_ledger": 0, "matched": 0, "ignored": 0},
    "skattekonto": None,
    "bank": None,
    **overrides,
  }


def manual_status(**overrides: Any) -> dict[str, Any]:
  return status(
    **{
      "account_key": "manual:2350",
      "kind": "manual",
      "account_number": "2350",
      "as_of": "2026-07-31T00:00:00.000Z",
      "external_balance": None,
      "ledger_balance": -250000,
      "difference": None,
      "unexplained_difference": None,
      "is_reconciled": False,
      "manual": {"specification": None},
      **overrides,
    }
  )


class StatusMock(Recorder):
  """getAccountStatus: a fresh copy of `result` per call (signOffAccount writes a stated balance into it)."""

  async def __call__(self, *args: Any, **kwargs: Any) -> Any:
    self.calls.append((args, kwargs))
    return copy.deepcopy(self.result)


class Mocks:
  def __init__(self) -> None:
    self.status = StatusMock(status())
    self.emit = Recorder()

  def last_status_call(self) -> tuple[tuple[Any, ...], dict[str, Any]]:
    args, kwargs = self.status.calls[-1]
    return args[1:], kwargs

  def emitted(self) -> list[tuple[str, dict[str, Any]]]:
    return [(call[0][0].type, call[0][0].payload.to_wire()) for call in self.emit.calls]


@pytest.fixture
def mocks(monkeypatch: pytest.MonkeyPatch) -> Mocks:
  m = Mocks()
  monkeypatch.setattr(accounts, "get_account_status", m.status)
  monkeypatch.setattr(event_bus, "emit", m.emit)
  return m


async def stored(session: AsyncSession, s: Seeded) -> list[dict[str, Any]]:
  result = await session.execute(
    text("""
      SELECT account_key, through_date::text, external_balance, ledger_balance, unexplained_difference, note, signed_by::text
        FROM account_reconciliations WHERE company_id = :c ORDER BY signed_at
    """),
    {"c": s.company_id},
  )
  return [dict(r) for r in result.mappings()]


async def earlier_signoff(session: AsyncSession, s: Seeded, through_date: str, account_key: str = "skattekonto") -> dict[str, Any]:
  return await signoff_store.insert_signoff(
    session,
    s.company_id,
    {
      "account_key": account_key,
      "through_date": through_date,
      "external_balance": 1000,
      "ledger_balance": 1000,
      "unexplained_difference": 0,
      "note": None,
      "signed_by": str(s.user_id),
    },
  )


def window(c: str = "2026-07-31", **extra: Any) -> dict[str, Any]:
  return {"today": TODAY, "window_to": c, "window_from": None, **extra}


class TestSignOffAccount:
  async def test_returns_none_for_an_unknown_account_key_and_for_a_key_the_engine_does_not_resolve(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    assert await sign_off_account(session, tenant.company_id, tenant.user_id, "nope", {"through_date": "2026-07-31"}) is None
    assert mocks.status.calls == []
    mocks.status.result = None
    assert await sign_off_account(session, tenant.company_id, tenant.user_id, "manual:1910", {"through_date": "2026-07-31"}, today=TODAY) is None
    assert mocks.last_status_call() == ((tenant.company_id, "manual:1910"), window())

  class TestManualAccounts:
    async def test_signs_with_the_stated_balance_when_it_equals_the_booked_one_recording_both(
      self, session: AsyncSession, tenant: Seeded, mocks: Mocks
    ) -> None:
      mocks.status.result = manual_status()
      result = await sign_off_account(
        session,
        tenant.company_id,
        tenant.user_id,
        "manual:2350",
        {"through_date": "2026-07-31", "external_balance": -250000, "note": "Enligt engagemangsbesked"},
        today=TODAY,
      )
      assert result is not None and result["dry_run"] is False
      [row] = await stored(session, tenant)
      assert (row["account_key"], row["external_balance"], row["ledger_balance"], row["unexplained_difference"]) == ("manual:2350", -250000, -250000, 0)

    async def test_treats_the_gap_between_stated_and_booked_as_the_unexplained_difference(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
      mocks.status.result = manual_status()
      with pytest.raises(ReconciliationSignoffError) as refused:
        await sign_off_account(
          session, tenant.company_id, tenant.user_id, "manual:2350", {"through_date": "2026-07-31", "external_balance": -249500}, today=TODAY
        )
      assert refused.value.code == "NOT_RECONCILED"
      forced = await sign_off_account(
        session,
        tenant.company_id,
        tenant.user_id,
        "manual:2350",
        {"through_date": "2026-07-31", "external_balance": -249500, "force": True, "note": "Amortering bokförs i augusti."},
        today=TODAY,
        dry_run=True,
      )
      assert forced is not None and forced["dry_run"] is True
      would = forced["would_sign"]
      assert (would["external_balance"], would["ledger_balance"], would["unexplained_difference"], would["forced"]) == (-249500, -250000, -500, True)

    async def test_still_needs_force_and_note_when_no_balance_is_stated(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
      mocks.status.result = manual_status()
      with pytest.raises(ReconciliationSignoffError) as refused:
        await sign_off_account(session, tenant.company_id, tenant.user_id, "manual:2350", {"through_date": "2026-07-31"}, today=TODAY)
      assert refused.value.code == "OUTSIDE_UNKNOWN"

    async def test_refuses_a_stated_balance_where_the_system_already_has_an_outside_truth(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
      mocks.status.result = manual_status(
        account_key="manual:1510",
        account_number="1510",
        external_balance=12000,
        ledger_balance=12000,
        unexplained_difference=0,
        is_reconciled=True,
        manual={"specification": {"provider": "ar", "amount": 12000}},
      )
      with pytest.raises(ReconciliationSignoffError) as ar:
        await sign_off_account(
          session, tenant.company_id, tenant.user_id, "manual:1510", {"through_date": "2026-07-31", "external_balance": 12000}, today=TODAY
        )
      assert ar.value.code == "EXTERNAL_BALANCE_NOT_ALLOWED"
      mocks.status.result = status()
      with pytest.raises(ReconciliationSignoffError) as skv:
        await sign_off_account(session, tenant.company_id, tenant.user_id, "skattekonto", {"through_date": "2026-07-31", "external_balance": 1000}, today=TODAY)
      assert skv.value.code == "EXTERNAL_BALANCE_NOT_ALLOWED"
      assert await stored(session, tenant) == []

  async def test_rejects_a_malformed_date_and_a_date_in_the_future(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    for through, code in (("31/07/2026", "INVALID_DATE"), ("2026-09-01", "DATE_IN_FUTURE")):
      with pytest.raises(ReconciliationSignoffError) as refused:
        await sign_off_account(session, tenant.company_id, tenant.user_id, "skattekonto", {"through_date": through}, today=TODAY)
      assert refused.value.code == code
    assert await stored(session, tenant) == []

  async def test_signs_a_reconciled_account_records_the_numbers_and_emits_reconciliation_signed_off(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    result = await sign_off_account(session, tenant.company_id, tenant.user_id, "skattekonto", {"through_date": "2026-07-31"}, today=TODAY)
    assert result is not None and result["dry_run"] is False
    assert (result["signoff"]["through_date"], result["signoff"]["unexplained_difference"]) == ("2026-07-31", 0)
    # The bridge is asked for through the requested date.
    assert mocks.last_status_call() == ((tenant.company_id, "skattekonto"), window())
    [row] = await stored(session, tenant)
    assert (row["account_key"], row["through_date"], row["signed_by"], row["note"]) == ("skattekonto", "2026-07-31", str(tenant.user_id), None)
    [(kind, payload)] = mocks.emitted()
    assert kind == "reconciliation.signed_off"
    assert (payload["accountKey"], payload["throughDate"], payload["signoffId"]) == ("skattekonto", "2026-07-31", result["signoff"]["id"])

  async def test_dry_run_previews_without_writing(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    result = await sign_off_account(session, tenant.company_id, tenant.user_id, "skattekonto", {"through_date": "2026-07-31"}, today=TODAY, dry_run=True)
    assert result is not None and result["dry_run"] is True
    would = result["would_sign"]
    assert (would["through_date"], would["is_reconciled"], would["forced"], would["previous_through_date"]) == ("2026-07-31", True, False, None)
    assert await stored(session, tenant) == []
    assert mocks.emit.calls == []

  async def test_refuses_an_unexplained_difference_unless_forced_with_a_note_then_records_the_difference(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    mocks.status.result = status(unexplained_difference=12.5, is_reconciled=False)
    with pytest.raises(ReconciliationSignoffError) as refused:
      await sign_off_account(session, tenant.company_id, tenant.user_id, "skattekonto", {"through_date": "2026-07-31"}, today=TODAY)
    assert refused.value.code == "NOT_RECONCILED"
    with pytest.raises(ReconciliationSignoffError) as no_note:
      await sign_off_account(session, tenant.company_id, tenant.user_id, "skattekonto", {"through_date": "2026-07-31", "force": True}, today=TODAY)
    assert no_note.value.code == "NOTE_REQUIRED"
    forced = await sign_off_account(
      session,
      tenant.company_id,
      tenant.user_id,
      "skattekonto",
      {"through_date": "2026-07-31", "force": True, "note": "Bankavgift 12,50 bokförs i augusti."},
      today=TODAY,
    )
    assert forced is not None and forced["dry_run"] is False
    [row] = await stored(session, tenant)
    assert (row["unexplained_difference"], row["note"]) == (12.5, "Bankavgift 12,50 bokförs i augusti.")

  async def test_trims_the_note_as_js_trim_does(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """Not a TS case: a note of only U+FEFF is empty to String.prototype.trim (str.strip would keep it)."""
    mocks.status.result = status(unexplained_difference=12.5, is_reconciled=False)
    with pytest.raises(ReconciliationSignoffError) as bom:
      await sign_off_account(
        session, tenant.company_id, tenant.user_id, "skattekonto", {"through_date": "2026-07-31", "force": True, "note": "\ufeff"}, today=TODAY
      )
    assert bom.value.code == "NOTE_REQUIRED"
    await sign_off_account(
      session, tenant.company_id, tenant.user_id, "skattekonto", {"through_date": "2026-07-31", "force": True, "note": "\x1c"}, today=TODAY
    )
    [row] = await stored(session, tenant)
    assert row["note"] == "\x1c"

  async def test_refuses_when_the_outside_balance_is_unknown(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    mocks.status.result = status(external_balance=None, unexplained_difference=None, is_reconciled=False)
    with pytest.raises(ReconciliationSignoffError) as refused:
      await sign_off_account(session, tenant.company_id, tenant.user_id, "skattekonto", {"through_date": "2026-07-31"}, today=TODAY)
    assert refused.value.code == "OUTSIDE_UNKNOWN"

  async def test_refuses_a_skattekonto_date_past_the_snapshot(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    mocks.status.result = status(as_of="2026-07-15T06:00:00Z")
    with pytest.raises(ReconciliationSignoffError) as refused:
      await sign_off_account(session, tenant.company_id, tenant.user_id, "skattekonto", {"through_date": "2026-07-31"}, today=TODAY)
    assert refused.value.code == "NOT_FETCHED_THROUGH"

  async def test_refuses_a_date_at_or_before_the_latest_active_sign_off(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    await earlier_signoff(session, tenant, "2026-07-31")
    for through in ("2026-07-31", "2026-06-30"):
      with pytest.raises(ReconciliationSignoffError) as refused:
        await sign_off_account(session, tenant.company_id, tenant.user_id, "skattekonto", {"through_date": through}, today=TODAY)
      assert refused.value.code == "ALREADY_SIGNED_OFF"
    # A later date is fine and the preview names what it supersedes.
    later = await sign_off_account(session, tenant.company_id, tenant.user_id, "skattekonto", {"through_date": "2026-08-15"}, today=TODAY, dry_run=True)
    assert later is not None and later["dry_run"] is True
    assert later["would_sign"]["previous_through_date"] == "2026-07-31"

  async def test_maps_a_unique_index_collision_to_signoff_race(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Another signer's row lands between the latest-sign-off read and the insert.
    await earlier_signoff(session, tenant, "2026-07-31")
    monkeypatch.setattr(signoff_store, "get_latest_signoff", Recorder(None))
    with pytest.raises(ReconciliationSignoffError) as refused:
      await sign_off_account(session, tenant.company_id, tenant.user_id, "skattekonto", {"through_date": "2026-07-31"}, today=TODAY)
    assert refused.value.code == "SIGNOFF_RACE"

  async def test_judges_a_bank_account_from_the_start_of_the_fiscal_period_that_covers_the_date(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    # A September-to-August company: judging from 1 January would drop the
    # opening balance and the autumn movements the page window includes.
    await session.execute(text("DELETE FROM fiscal_periods WHERE id = :id"), {"id": tenant.fiscal_period_id})
    await insert_fiscal_period(session, tenant.user_id, tenant.company_id, period_start=date(2025, 9, 1), period_end=date(2026, 8, 31), name="2025/26")
    await cash_account(session, tenant.company_id, "1930", account_id=UUID(CASH))
    mocks.status.result = status(account_key=BANK, kind="bank", account_number="1930", as_of="2026-09-02T10:00:00Z")
    await sign_off_account(session, tenant.company_id, tenant.user_id, BANK, {"through_date": "2026-08-31"}, today="2026-09-02")
    assert mocks.last_status_call() == ((tenant.company_id, BANK), {"today": "2026-09-02", "window_from": "2025-09-01", "window_to": "2026-08-31"})

  async def test_leaves_the_window_default_alone_when_no_fiscal_period_covers_the_date_and_never_for_non_bank_keys(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    await session.execute(text("DELETE FROM fiscal_periods WHERE id = :id"), {"id": tenant.fiscal_period_id})
    await cash_account(session, tenant.company_id, "1930", account_id=UUID(CASH))
    mocks.status.result = status(account_key=BANK, kind="bank", account_number="1930")
    await sign_off_account(session, tenant.company_id, tenant.user_id, BANK, {"through_date": "2026-07-31"}, today=TODAY)
    assert mocks.last_status_call() == ((tenant.company_id, BANK), window())
    mocks.status.result = status()
    await sign_off_account(session, tenant.company_id, tenant.user_id, "skattekonto", {"through_date": "2026-07-31"}, today=TODAY)
    assert mocks.last_status_call() == ((tenant.company_id, "skattekonto"), window())

  async def test_names_the_unexplained_amount_on_a_not_reconciled_refusal_so_a_dialog_can_show_it(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    mocks.status.result = status(unexplained_difference=53717, is_reconciled=False)
    with pytest.raises(ReconciliationSignoffError) as refused:
      await sign_off_account(session, tenant.company_id, tenant.user_id, "skattekonto", {"through_date": "2026-07-31"}, today=TODAY)
    assert (refused.value.code, refused.value.details) == ("NOT_RECONCILED", {"unexplained_difference": 53717})

  async def test_404s_none_when_the_status_says_the_account_does_not_exist_for_the_company(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    mocks.status.result = None
    assert await sign_off_account(session, tenant.company_id, tenant.user_id, BANK, {"through_date": "2026-07-31"}, today=TODAY) is None


class TestReopenSignoff:
  async def test_stamps_the_row_emits_reconciliation_reopened_and_returns_the_updated_row(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    signed = await earlier_signoff(session, tenant, "2026-07-31")
    result = await reopen_signoff(session, tenant.company_id, tenant.user_id, "skattekonto", signed["id"], reason=" sen rad ")
    assert result is not None
    assert (result["reopened_by"], result["reopen_reason"]) == (str(tenant.user_id), "sen rad")
    [(kind, payload)] = mocks.emitted()
    assert kind == "reconciliation.reopened"
    assert (payload["signoffId"], payload["reason"]) == (signed["id"], "sen rad")

  async def test_trims_the_reason_as_js_trim_does(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """Not a TS case: a reason of only U+FEFF is no reason."""
    signed = await earlier_signoff(session, tenant, "2026-07-31")
    result = await reopen_signoff(session, tenant.company_id, tenant.user_id, "skattekonto", signed["id"], reason="\ufeff")
    assert result is not None and result["reopen_reason"] is None

  async def test_refuses_a_missing_or_already_reopened_sign_off_and_reports_a_lost_race(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    missing = "77777777-7777-4777-8777-777777777777"
    with pytest.raises(ReconciliationSignoffError) as not_found:
      await reopen_signoff(session, tenant.company_id, tenant.user_id, "skattekonto", missing)
    assert not_found.value.code == "SIGNOFF_NOT_FOUND"

    signed = await earlier_signoff(session, tenant, "2026-07-31")
    await signoff_store.stamp_reopen(session, tenant.company_id, signed["id"], reopened_by=tenant.user_id, reason=None)
    with pytest.raises(ReconciliationSignoffError) as twice:
      await reopen_signoff(session, tenant.company_id, tenant.user_id, "skattekonto", signed["id"])
    assert twice.value.code == "ALREADY_REOPENED"

    # The read still saw it active; someone else's stamp landed first, so the guarded update matches nothing.
    monkeypatch.setattr(signoff_store, "get_signoff_by_id", Recorder(signed))
    with pytest.raises(ReconciliationSignoffError) as race:
      await reopen_signoff(session, tenant.company_id, tenant.user_id, "skattekonto", signed["id"])
    assert race.value.code == "SIGNOFF_RACE"

  async def test_returns_none_for_an_unknown_account_key(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    assert await reopen_signoff(session, tenant.company_id, tenant.user_id, "nope", "77777777-7777-4777-8777-777777777777") is None
