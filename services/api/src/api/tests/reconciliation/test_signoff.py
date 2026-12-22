"""src/lib/reconciliation/__tests__/signoff.test.ts. The account status (service.ts getAccountStatus) is replaced with the
status each TS case queued, as the TS did; the sign-off store runs on real account_reconciliations rows (the TS mocked
it), so "insertSignoff was called with" becomes the row the sign-off left, a queued latest sign-off is a real earlier
one, and the races are real: a unique-index collision on insert, an already-stamped row on reopen. The cases that need
signoff.ts's bank balance comparison are behind_pin on it (reconciliation.delta.05); they fake the booked balance as
api.reconciliation.bank_balance_check.booked_balance_on_day (reconciliation.api.05), called through its module."""

import copy
import importlib
import importlib.util
import re
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.events.bus import event_bus
from api.reconciliation import accounts, signoff_store
from api.reconciliation.signoff import ReconciliationSignoffError, reopen_signoff, sign_off_account
from api.tests.fixtures.pg import Seeded, insert_fiscal_period
from api.tests.port_manifest import behind_pin
from api.tests.reconciliation.conftest import Recorder
from api.tests.reconciliation.rows import cash_account
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TODAY = "2026-08-23"
CASH = "11111111-1111-4111-8111-111111111111"
BANK = f"bank:{CASH}"
BALANCE_CHECK = "api.reconciliation.bank_balance_check"


def at_pin(reason: str) -> pytest.MarkDecorator:
  return behind_pin("files", "src/lib/reconciliation/signoff.ts", reason)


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
    self.booked_on_day = Recorder()

  def last_status_call(self) -> tuple[tuple[Any, ...], dict[str, Any]]:
    args, kwargs = self.status.calls[-1]
    return args[1:], kwargs

  def last_window(self) -> tuple[Any, Any, Any]:
    kwargs = self.last_status_call()[1]
    return kwargs["today"], kwargs.get("window_from"), kwargs["window_to"]

  def emitted(self) -> list[tuple[str, dict[str, Any]]]:
    return [(call[0][0].type, call[0][0].payload.to_wire()) for call in self.emit.calls]


@pytest.fixture
def mocks(monkeypatch: pytest.MonkeyPatch) -> Mocks:
  m = Mocks()
  monkeypatch.setattr(accounts, "get_account_status", m.status)
  monkeypatch.setattr(event_bus, "emit", m.emit)
  if importlib.util.find_spec(BALANCE_CHECK) is not None:
    monkeypatch.setattr(importlib.import_module(BALANCE_CHECK), "booked_balance_on_day", m.booked_on_day)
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

  async def test_previews_the_status_own_is_reconciled_explained_but_rows_still_open_signs_unforced(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    """crm#1183: the preview said true while the status said false."""
    mocks.status.result = status(
      unexplained_difference=0,
      is_reconciled=False,
      counts={"proposed": 0, "unmatched_external": 1, "unmatched_ledger": 2, "matched": 0, "ignored": 0},
    )
    result = await sign_off_account(session, tenant.company_id, tenant.user_id, "skattekonto", {"through_date": "2026-07-31"}, today=TODAY, dry_run=True)
    assert result is not None and result["dry_run"] is True
    would = result["would_sign"]
    assert (would["unexplained_difference"], would["is_reconciled"], would["forced"]) == (0, False, False)
    assert await stored(session, tenant) == []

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
    assert mocks.last_window() == ("2026-09-02", "2025-09-01", "2026-08-31")

  async def test_leaves_the_window_default_alone_when_no_fiscal_period_covers_the_date_and_never_for_non_bank_keys(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    await session.execute(text("DELETE FROM fiscal_periods WHERE id = :id"), {"id": tenant.fiscal_period_id})
    await cash_account(session, tenant.company_id, "1930", account_id=UUID(CASH))
    mocks.status.result = status(account_key=BANK, kind="bank", account_number="1930")
    await sign_off_account(session, tenant.company_id, tenant.user_id, BANK, {"through_date": "2026-07-31"}, today=TODAY)
    assert mocks.last_window() == (TODAY, None, "2026-07-31")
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


class TestTheBankBalanceOnTheThroughDate:
  """The bank's own balance against the books at the end of the date, beside the bridge that decides."""

  TODAY = "2026-11-24"
  THROUGH = "2026-10-31"

  def bank_status(self, bank: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    return status(
      **{
        "account_key": BANK,
        "kind": "bank",
        "account_number": "1930",
        "as_of": "2026-11-24T08:00:00Z",
        "external_balance": None,
        "ledger_balance": 4200,
        "bank": bank,
        **overrides,
      }
    )

  def check(self, bank_balance: int, booked_balance: int, **overrides: Any) -> dict[str, Any]:
    return {
      "balance_check": {
        "as_of": self.THROUGH,
        "fetched_at": None,
        "balance_type": None,
        "bank_balance": bank_balance,
        "booked_balance": booked_balance,
        "difference": bank_balance - booked_balance,
        "unbooked": {"count": 0, "total": 0},
        "before_history": None,
        "ignored": {"count": 0, "total": 0},
        "rest": bank_balance - booked_balance,
        **overrides,
      },
      "balance_check_refusal": None,
    }

  def refused(self, code: str | None) -> dict[str, Any]:
    return {"balance_check": None, "balance_check_refusal": code}

  async def sign(self, session: AsyncSession, s: Seeded, *, dry_run: bool = False, **body: Any) -> dict[str, Any]:
    result = await sign_off_account(session, s.company_id, s.user_id, BANK, {"through_date": self.THROUGH, **body}, today=self.TODAY, dry_run=dry_run)
    assert result is not None and result["dry_run"] is dry_run
    return result

  @at_pin("the status is read with the balance check on the date")
  async def test_asks_for_the_balance_check_on_the_date_for_a_bank_account_only(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """The balanceCheckOn half of the two window cases above."""
    await cash_account(session, tenant.company_id, "1930", account_id=UUID(CASH))
    mocks.status.result = self.bank_status(self.check(1, 1))
    await self.sign(session, tenant)
    assert mocks.last_status_call()[1]["balance_check_on"] == self.THROUGH
    mocks.status.result = status()
    await sign_off_account(session, tenant.company_id, tenant.user_id, "skattekonto", {"through_date": "2026-07-31"}, today=TODAY)
    assert mocks.last_status_call()[1].get("balance_check_on") is None

  @at_pin("the bank balance comparison")
  async def test_shows_the_balances_side_by_side_and_warns_about_nothing_when_they_match(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    mocks.status.result = self.bank_status(self.check(12345, 12345))
    would = (await self.sign(session, tenant, dry_run=True))["would_sign"]
    shown = would["bank_balance"]
    assert (shown["as_of"], shown["bank_balance"], shown["booked_balance"], shown["difference"]) == (self.THROUGH, 12345, 12345, 0)
    assert would["warning"] is None
    assert mocks.booked_on_day.calls == []

  @at_pin("the bank balance comparison")
  async def test_warns_in_plain_swedish_when_they_differ_and_still_records_the_sign_off_with_nothing_else_changed(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    await cash_account(session, tenant.company_id, "1930", account_id=UUID(CASH))
    mocks.status.result = self.bank_status(self.check(12345, 12000))
    result = await self.sign(session, tenant)
    assert result["warning"]["code"] == "BANK_BALANCE_DIFFERS"
    assert re.match(
      r"^Bankens saldo per 2026-10-31 är 12\s345\skr, men 1930 visar 12\s000\skr samma dag: en skillnad på 345\skr\.", result["warning"]["message"]
    )
    assert result["bank_balance"] == {
      "as_of": self.THROUGH,
      "bank_balance": 12345,
      "booked_balance": 12000,
      "difference": 345,
      "unbooked": {"count": 0, "total": 0},
      "before_history": None,
      "rest": 345,
    }
    # The bridge still decides; the stored row carries no bank balance.
    [row] = await stored(session, tenant)
    assert (row["through_date"], row["external_balance"], row["ledger_balance"], row["unexplained_difference"]) == (self.THROUGH, None, 4200, 0)
    assert result["signoff"]["through_date"] == self.THROUGH

  @at_pin("the booked balance for a day the bank has none for")
  async def test_warns_that_the_bank_has_no_balance_for_the_date_gives_the_booked_one_and_still_signs(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    await cash_account(session, tenant.company_id, "1930", account_id=UUID(CASH))
    mocks.status.result = self.bank_status(self.refused("NO_BANK_BALANCE"))
    mocks.booked_on_day.result = 12000
    result = await self.sign(session, tenant)
    assert [c[0][1:] for c in mocks.booked_on_day.calls] == [(tenant.company_id, "1930", self.THROUGH)]
    assert result["bank_balance"] == {
      "as_of": self.THROUGH,
      "bank_balance": None,
      "booked_balance": 12000,
      "difference": None,
      "unbooked": None,
      "before_history": None,
      "rest": None,
    }
    assert result["warning"]["code"] == "NO_BANK_BALANCE"
    assert re.match(
      r"^Det finns inget saldo från banken per 2026-10-31 att jämföra 1930 med \(bokfört samma dag: 12\s000\skr\)\.", result["warning"]["message"]
    )
    assert len(await stored(session, tenant)) == 1

  @at_pin("the parts of the difference")
  async def test_names_the_parts_of_the_difference_rows_without_a_verifikat_and_what_lies_before_the_banks_first_row(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    before = {"history_start": "2026-10-13", "bank_balance": 50000, "booked_balance": 0, "difference": 50000}
    mocks.status.result = self.bank_status(self.check(62345, 12000, unbooked={"count": 2, "total": 345}, before_history=before, rest=0))
    would = (await self.sign(session, tenant, dry_run=True))["would_sign"]
    shown = would["bank_balance"]
    assert (shown["unbooked"], shown["rest"]) == ({"count": 2, "total": 345}, 0)
    assert shown["before_history"] == {"history_start": "2026-10-13", "difference": 50000}
    message = would["warning"]["message"]
    unbooked = r" 2 banktransaktioner utan verifikation står för 345\skr\."
    before_bank = r" Av skillnaden ligger 50\s000\skr före bankens första transaktion 2026-10-13, oftast ett ingående saldo som aldrig bokfördes\."
    assert re.search(unbooked + before_bank + " Signeringen stoppas inte av det", message)

  @at_pin("no claim for a currency the books do not hold")
  async def test_claims_nothing_for_an_account_in_another_currency_than_the_books_and_warns_when_the_check_failed(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    for bank, currency in ((self.refused("FOREIGN_CURRENCY_ACCOUNT"), "EUR"), (self.refused("NO_FISCAL_PERIOD"), "SEK")):
      mocks.status.result = self.bank_status(bank, currency=currency)
      would = (await self.sign(session, tenant, dry_run=True))["would_sign"]
      assert (would["bank_balance"], would["warning"]) == (None, None)
    mocks.status.result = self.bank_status(self.refused(None))
    failed = (await self.sign(session, tenant, dry_run=True))["would_sign"]
    assert failed["warning"]["code"] == "NO_BANK_BALANCE"
    assert mocks.booked_on_day.calls == []

  @at_pin("the comparison on a refusal")
  async def test_puts_the_comparison_on_a_not_reconciled_refusal_too_so_the_dialog_shows_it_before_a_forced_sign_off(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    mocks.status.result = self.bank_status(self.check(12345, 12000), unexplained_difference=345, is_reconciled=False)
    with pytest.raises(ReconciliationSignoffError) as refused:
      await self.sign(session, tenant, dry_run=True)
    assert refused.value.code == "NOT_RECONCILED"
    details = refused.value.details or {}
    assert details["unexplained_difference"] == 345
    shown = details["bank_balance"]
    assert (shown["bank_balance"], shown["booked_balance"], shown["difference"]) == (12345, 12000, 345)
    assert details["warning"]["code"] == "BANK_BALANCE_DIFFERS"

  class TestAStatedBalanceOnABankAccountNoBankConnectionFeeds:
    def account(self, mocks: Mocks, **overrides: Any) -> None:
      """An account the bank gives no balance for, on 1940, the bridge 640 short."""
      outer = TestTheBankBalanceOnTheThroughDate()
      code = overrides.pop("refusal", "NO_BANK_BALANCE")
      mocks.status.result = outer.bank_status(
        outer.refused(code), **{"account_number": "1940", "unexplained_difference": 640, "is_reconciled": False, **overrides}
      )

    async def sign(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
      return await TestTheBankBalanceOnTheThroughDate().sign(*args, **kwargs)

    @at_pin("a stated balance on an unconnected bank account")
    async def test_signs_against_the_booked_balance_at_the_end_of_the_date_as_a_manual_account_does_and_records_both(
      self, session: AsyncSession, tenant: Seeded, mocks: Mocks
    ) -> None:
      await cash_account(session, tenant.company_id, "1940", account_id=UUID(CASH))
      self.account(mocks)
      mocks.booked_on_day.result = Decimal("8150.5")
      result = await self.sign(session, tenant, external_balance=8150.5)
      assert [c[0][1:] for c in mocks.booked_on_day.calls] == [(tenant.company_id, "1940", "2026-10-31")]
      # The bridge's 640 is not what is judged: the stated balance is.
      [row] = await stored(session, tenant)
      assert (row["external_balance"], row["ledger_balance"], row["unexplained_difference"]) == (Decimal("8150.5"), Decimal("8150.5"), 0)
      # The statement's balance answers the bank having none.
      assert result["warning"] is None

    @at_pin("a stated balance on an unconnected bank account")
    async def test_refuses_a_stated_balance_that_differs_from_the_books_unless_forced_and_then_records_the_difference(
      self, session: AsyncSession, tenant: Seeded, mocks: Mocks
    ) -> None:
      await cash_account(session, tenant.company_id, "1940", account_id=UUID(CASH))
      self.account(mocks)
      mocks.booked_on_day.result = Decimal("8150.5")
      with pytest.raises(ReconciliationSignoffError) as refused:
        await self.sign(session, tenant, dry_run=True, external_balance=8000)
      assert (refused.value.code, (refused.value.details or {})["unexplained_difference"]) == ("NOT_RECONCILED", Decimal("150.5"))
      result = await self.sign(session, tenant, dry_run=True, external_balance=8000, force=True, note="Kortköp som bokförs i november.")
      would = result["would_sign"]
      assert (would["external_balance"], would["ledger_balance"], would["unexplained_difference"]) == (8000, Decimal("8150.5"), Decimal("150.5"))
      assert (would["forced"], would["warning"]) == (True, None)

    async def test_still_refuses_it_on_a_bank_account_a_bank_connection_feeds(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
      connection = UUID("33333333-3333-4333-8333-333333333333")
      await session.execute(
        text("INSERT INTO bank_connections (id, user_id, company_id, bank_name, status) VALUES (:id, :u, :c, 'Testbanken', 'active')"),
        {"id": connection, "u": tenant.user_id, "c": tenant.company_id},
      )
      await cash_account(session, tenant.company_id, "1940", account_id=UUID(CASH), bank_connection_id=connection)
      self.account(mocks)
      with pytest.raises(ReconciliationSignoffError) as refused:
        await self.sign(session, tenant, external_balance=8150.5)
      assert refused.value.code == "EXTERNAL_BALANCE_NOT_ALLOWED"
      assert await stored(session, tenant) == []

    async def test_takes_none_for_an_account_whose_row_is_gone_by_the_time_it_is_read(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
      self.account(mocks)
      with pytest.raises(ReconciliationSignoffError) as refused:
        await self.sign(session, tenant, external_balance=8150.5)
      assert refused.value.code == "EXTERNAL_BALANCE_NOT_ALLOWED"
      assert await stored(session, tenant) == []

    @at_pin("the refusal names the currency")
    async def test_refuses_it_on_an_account_kept_in_another_currency_than_the_books(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
      await cash_account(session, tenant.company_id, "1932", currency="EUR", account_id=UUID(CASH))
      self.account(mocks, refusal="FOREIGN_CURRENCY_ACCOUNT", account_number="1932", currency="EUR")
      with pytest.raises(ReconciliationSignoffError) as refused:
        await self.sign(session, tenant, external_balance=700)
      assert refused.value.code == "EXTERNAL_BALANCE_NOT_ALLOWED"
      assert "annan valuta än bokföringen" in refused.value.message
      assert await stored(session, tenant) == []

    @at_pin("the bank balance comparison")
    async def test_without_a_stated_balance_judges_the_bridge_as_before(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
      # The TS also asserts that no cash account is read: here there is none, which a read would take as connected.
      self.account(mocks, unexplained_difference=0, is_reconciled=True)
      mocks.booked_on_day.result = Decimal("8150.5")
      would = (await self.sign(session, tenant, dry_run=True))["would_sign"]
      assert (would["external_balance"], would["unexplained_difference"], would["warning"]["code"]) == (None, 0, "NO_BANK_BALANCE")

  @at_pin("the preview's bank_balance and warning")
  async def test_carries_no_bank_comparison_for_the_skattekonto_or_a_manual_account(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    for key, result in (("skattekonto", status()), ("manual:2350", manual_status(external_balance=-250000, unexplained_difference=0))):
      mocks.status.result = result
      signed = await sign_off_account(session, tenant.company_id, tenant.user_id, key, {"through_date": "2026-07-31"}, today=TODAY, dry_run=True)
      assert signed is not None
      assert (signed["would_sign"]["bank_balance"], signed["would_sign"]["warning"]) == (None, None)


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
