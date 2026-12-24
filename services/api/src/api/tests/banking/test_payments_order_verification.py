"""Ports of src/lib/payments/orders/__tests__/verification-state.test.ts (9), verification-record.test.ts (5) and readiness.test.ts
(12, 24 with the parametrized ones): where a company's verification at the payment provider stands, the stored record behind it
(real rows) and the readiness every surface derives."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.transactions.bank_feed_invites import iso_ms
from api.transactions.payments.order_readiness import payments_readiness, verification_readiness, verification_required_for, verification_step
from api.transactions.payments.order_verification_record import (
  VERIFICATION_RECORD_COLUMNS,
  VERIFICATION_REFRESH_AFTER,
  read_verification_record,
  record_verification_check,
  record_verification_link,
  verification_needs_refresh,
)
from api.transactions.payments.order_verification_state import (
  FORM_OUT_STATES,
  NEEDS_LINK_STATES,
  RENEWAL_DUE_STATES,
  VERIFICATION_LINK_TTL,
  VERIFICATION_RENEWAL_NOTICE_DAYS,
  VERIFICATION_STATES,
  derive_verification_state,
  verification_link_expires_at,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# A Tuesday midday in Stockholm (summer time): 2026-10-13 12:00 local.
NOW = datetime(2026, 10, 13, 10, tzinfo=UTC)
HOUR = timedelta(hours=1)


def record(**overrides: Any) -> dict[str, Any]:
  return {"status": "unknown", "valid_until": None, "link_created_at": None, "link_expires_at": None, "handed_off_at": None, **overrides}


def link(created_at: datetime, handed_off: bool = False) -> dict[str, Any]:
  created = iso_ms(created_at)
  return {"link_created_at": created, "link_expires_at": verification_link_expires_at(created_at), "handed_off_at": created if handed_off else None}


def state(now: datetime = NOW, **overrides: Any) -> str:
  return derive_verification_state(record(**overrides), now)["state"]


def dated(valid_until: str | None, now: datetime = NOW) -> tuple[str, Any]:
  derived = derive_verification_state(record(status="valid", valid_until=valid_until), now)
  return derived["state"], derived["days_left"]


class TestDeriveVerificationState:
  def test_lists_every_state_once_and_groups_them_for_the_readers(self) -> None:
    assert VERIFICATION_STATES == ("not_started", "form_open", "awaiting_signatory", "link_expired", "valid", "expiring", "expired")
    assert FORM_OUT_STATES == ("form_open", "awaiting_signatory")
    assert RENEWAL_DUE_STATES == ("expiring", "expired")
    assert NEEDS_LINK_STATES == ("not_started", "link_expired", "expiring", "expired")

  def test_is_not_started_with_nothing_on_file_or_with_an_unknown_answer_and_no_form(self) -> None:
    assert derive_verification_state(None, NOW) == {
      "state": "not_started",
      "status": "unknown",
      "valid_until": None,
      "link_expires_at": None,
      "days_left": None,
      "renewal_form_open": False,
    }
    assert state() == "not_started"
    assert state(status="invalid") == "not_started"

  def test_is_form_open_while_a_link_under_24_hours_old_exists_awaiting_signatory_when_handed_off(self) -> None:
    created = NOW - HOUR
    opened = derive_verification_state(record(status="invalid", **link(created)), NOW)
    assert (opened["state"], opened["link_expires_at"]) == ("form_open", iso_ms(created + VERIFICATION_LINK_TTL))
    assert state(status="invalid", **link(created, True)) == "awaiting_signatory"
    # The provider has not answered at all yet: still the form's state.
    assert state(**link(created)) == "form_open"

  def test_turns_link_expired_at_exactly_24_hours_and_stays_open_one_second_before(self) -> None:
    exactly = NOW - VERIFICATION_LINK_TTL
    assert state(status="invalid", **link(exactly)) == "link_expired"
    assert state(status="invalid", **link(exactly, True)) == "link_expired"
    assert state(status="invalid", **link(exactly + timedelta(seconds=1))) == "form_open"
    # A record from before link_expires_at was stored falls back to created + 24 h.
    legacy = derive_verification_state(record(status="invalid", link_created_at=iso_ms(exactly)), NOW)
    assert (legacy["state"], legacy["link_expires_at"]) == ("link_expired", iso_ms(NOW))

  def test_is_valid_far_from_the_date_expiring_at_30_days_and_inside_expired_once_the_date_has_passed(self) -> None:
    assert dated("2027-10-03") == ("valid", 355)
    assert dated("2026-11-13") == ("valid", 31)
    assert dated("2026-11-12") == ("expiring", VERIFICATION_RENEWAL_NOTICE_DAYS)
    assert dated("2026-10-13") == ("expiring", 0)
    assert dated("2026-10-12") == ("expired", -1)
    # Valid without a date: valid, nothing to count down.
    assert dated(None) == ("valid", None)

  def test_counts_the_days_on_the_swedish_calendar_day_not_the_utc_one(self) -> None:
    # 22:30Z on the 13th is already the 14th in Stockholm.
    late_evening = datetime(2026, 10, 13, 22, 30, tzinfo=UTC)
    assert dated("2026-11-13", late_evening) == ("expiring", 30)
    assert dated("2026-10-14", late_evening) == ("expiring", 0)

  def test_is_expired_once_a_verified_company_is_invalid_and_link_expired_only_for_a_link_made_after_the_lapse(self) -> None:
    lapsed = {"status": "invalid", "valid_until": "2026-09-30"}
    derived = derive_verification_state(record(**lapsed), NOW)
    assert (derived["state"], derived["days_left"]) == ("expired", -13)
    # A link from the first verification, long dead: history.
    assert state(**lapsed, **link(datetime(2025, 9, 29, 9, tzinfo=UTC))) == "expired"
    # A renewal link created after the lapse that ran out: the page offers a new one.
    assert state(**lapsed, **link(datetime(2026, 10, 10, 9, tzinfo=UTC))) == "link_expired"
    # A live renewal link outranks the lapse.
    assert state(**lapsed, **link(NOW - 2 * HOUR)) == "form_open"
    assert state(**lapsed, **link(NOW - 2 * HOUR, True)) == "awaiting_signatory"
    # Revoked while the date still lies ahead: expired, whatever dead link exists.
    assert state(status="invalid", valid_until="2027-01-01", **link(datetime(2026, 10, 1, 9, tzinfo=UTC))) == "expired"

  def test_keeps_a_still_valid_verification_while_a_renewal_form_is_open_and_says_so(self) -> None:
    def renewal(valid_until: str, created_at: datetime) -> tuple[str, bool]:
      derived = derive_verification_state(record(status="valid", valid_until=valid_until, **link(created_at)), NOW)
      return derived["state"], derived["renewal_form_open"]

    assert renewal("2026-11-01", NOW - HOUR) == ("expiring", True)
    assert renewal("2027-11-01", NOW - HOUR) == ("valid", True)
    assert renewal("2026-11-01", NOW - 2 * VERIFICATION_LINK_TTL) == ("expiring", False)

  def test_computes_a_link_expiry_24_hours_after_creation(self) -> None:
    assert verification_link_expires_at(datetime(2026, 10, 13, 9, tzinfo=UTC)) == "2026-10-14T09:00:00.000Z"


def stored(**overrides: Any) -> dict[str, Any]:
  return record(**{"status": "valid", "valid_until": "2027-10-03", "checked_at": iso_ms(NOW - timedelta(minutes=1)), **overrides})


class TestVerificationNeedsRefresh:
  def test_asks_the_provider_with_nothing_on_file_when_forced_and_once_the_answer_is_six_hours_old(self) -> None:
    assert verification_needs_refresh(None, NOW)
    assert verification_needs_refresh(stored(checked_at=None), NOW)
    assert not verification_needs_refresh(stored(), NOW)
    assert verification_needs_refresh(stored(), NOW, True)
    assert verification_needs_refresh(stored(checked_at=iso_ms(NOW - VERIFICATION_REFRESH_AFTER)), NOW)
    assert not verification_needs_refresh(stored(checked_at=iso_ms(NOW - VERIFICATION_REFRESH_AFTER + timedelta(seconds=1))), NOW)

  def test_asks_while_a_form_is_out_since_the_person_waits_for_the_answer_to_change(self) -> None:
    form_out = stored(status="invalid", valid_until=None, **link(NOW - HOUR))
    assert verification_needs_refresh(form_out, NOW)
    assert verification_needs_refresh({**form_out, "handed_off_at": form_out["link_created_at"]}, NOW)
    # An expired link is not a form out: the fresh answer stands.
    dead = {**form_out, "link_created_at": "2026-10-01T09:00:00Z", "link_expires_at": "2026-10-02T09:00:00Z"}
    assert not verification_needs_refresh(dead, NOW)


@pytest.mark.asyncio
class TestTheRecordWrites:
  async def row(self, session: AsyncSession, company: UUID) -> dict[str, Any]:
    result = await session.execute(text("SELECT * FROM company_payment_verifications WHERE company_id = :c"), {"c": company})
    return dict(result.mappings().one())

  async def test_never_selects_the_form_url(self, session: AsyncSession, company: UUID) -> None:
    assert "link_url" not in VERIFICATION_RECORD_COLUMNS
    await record_verification_link(session, company, url="https://kyc.example/?i=1", created_at=NOW, started_by=None, handed_off=False)
    read = await read_verification_record(session, company)
    assert read is not None
    assert "link_url" not in read

  async def test_reads_one_row_per_company_and_upserts_the_check_without_touching_the_link_columns(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    assert await read_verification_record(session, company) is None
    await record_verification_link(session, company, url="https://kyc.example/?i=1", created_at=NOW - HOUR, started_by=user.id, handed_off=True)
    before = await self.row(session, company)
    await record_verification_check(session, company, status="valid", valid_until="2027-10-03", checked_at=NOW)
    after = await self.row(session, company)
    assert (after["status"], str(after["valid_until"]), after["checked_at"]) == ("valid", "2027-10-03", NOW)
    kept = ("link_url", "link_created_at", "link_expires_at", "handed_off_at", "started_by")
    assert [after[k] for k in kept] == [before[k] for k in kept]
    read = await read_verification_record(session, company)
    assert read is not None
    assert (read["status"], read["valid_until"], read["started_by"]) == ("valid", "2027-10-03", str(user.id))

  async def test_stores_a_new_link_with_its_24_hour_expiry_and_a_hand_off_mark_that_follows_this_link_only(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    async def start(n: int, **options: Any) -> dict[str, Any]:
      expires = await record_verification_link(session, company, url=f"https://kyc.example/?instanceId={n}", created_at=NOW, **options)
      assert expires == "2026-10-14T10:00:00.000Z"
      return await self.row(session, company)

    first = await start(1, started_by=user.id, handed_off=True)
    assert (first["link_url"], first["link_created_at"], first["link_expires_at"], first["handed_off_at"], first["started_by"]) == (
      "https://kyc.example/?instanceId=1",
      NOW,
      NOW + VERIFICATION_LINK_TTL,
      NOW,
      user.id,
    )
    second = await start(2, started_by=None, handed_off=False)
    assert (second["link_url"], second["handed_off_at"], second["started_by"]) == ("https://kyc.example/?instanceId=2", None, None)


CORPORATE = {"payable": True, "account_context": "corporate"}
PERSONAL = {"payable": True, "account_context": "private"}
UNPAYABLE = {"payable": False, "account_context": "corporate"}


def ready(accounts: list[dict[str, Any]], verification: str | None, available: bool = True) -> str:
  return payments_readiness(available=available, accounts=accounts, verification={"state": verification} if verification else None)


def test_asks_for_the_verification_in_the_corporate_context_only_as_the_signing_gate_does() -> None:
  assert verification_required_for("corporate")
  assert not verification_required_for("private")


class TestVerificationReadiness:
  READS = {
    "not_started": "verification_needed",
    "form_open": "verification_pending",
    "awaiting_signatory": "verification_pending",
    "link_expired": "verification_needed",
    "valid": "ready",
    "expiring": "ready",
    "expired": "verification_needed",
  }

  @pytest.mark.parametrize(("state", "readiness"), READS.items())
  def test_reads_the_state(self, state: Any, readiness: str) -> None:
    assert verification_readiness(state) == readiness

  def test_covers_every_verification_state(self) -> None:
    assert set(self.READS) == set(VERIFICATION_STATES)

  def test_is_unknown_when_the_verification_could_not_be_read(self) -> None:
    assert verification_readiness(None) == "verification_unknown"


class TestPaymentsReadiness:
  def test_is_unavailable_whatever_else_is_known_when_payments_are_not_open_to_the_company(self) -> None:
    assert ready([CORPORATE], "valid", available=False) == "unavailable"
    assert ready([], None, available=False) == "unavailable"

  def test_is_no_account_when_no_account_can_pay_before_the_verification_is_asked(self) -> None:
    assert ready([], "not_started") == "no_account"
    assert ready([UNPAYABLE], "not_started") == "no_account"

  def test_follows_the_verification_when_a_payable_account_pays_in_the_corporate_context(self) -> None:
    assert ready([CORPORATE], "valid") == "ready"
    assert ready([CORPORATE], "not_started") == "verification_needed"
    assert ready([CORPORATE], "awaiting_signatory") == "verification_pending"
    assert ready([CORPORATE], "expired") == "verification_needed"
    assert ready([CORPORATE], None) == "verification_unknown"

  def test_is_ready_without_the_verification_when_every_payable_account_is_the_owners_private_one(self) -> None:
    assert ready([PERSONAL], "not_started") == "ready"
    assert ready([PERSONAL, UNPAYABLE], None) == "ready"

  def test_asks_for_the_verification_when_any_payable_account_needs_it(self) -> None:
    assert ready([PERSONAL, CORPORATE], "not_started") == "verification_needed"


class TestVerificationStep:
  @pytest.mark.parametrize(
    ("state", "step"),
    [
      ("not_started", "verify"),
      ("form_open", "new_link"),
      ("awaiting_signatory", "new_link"),
      ("link_expired", "new_link"),
      ("valid", "none"),
      ("expiring", "renew"),
      ("expired", "renew"),
    ],
  )
  def test_without_a_form_at_hand(self, state: Any, step: str) -> None:
    assert verification_step(state) == step

  def test_leaves_no_unverified_state_without_a_way_forward_when_the_link_is_not_at_hand(self) -> None:
    # A form handed to a firmatecknare whose link is lost must not hold the company until the 24 hours pass.
    assert {verification_step(state) for state in VERIFICATION_STATES if state != "valid"} == {"verify", "new_link", "renew"}

  def test_opens_the_form_again_while_it_is_out_and_its_link_is_at_hand(self) -> None:
    assert verification_step("form_open", form_at_hand=True) == "open_form"
    assert verification_step("awaiting_signatory", form_at_hand=True) == "open_form"
    # A link at hand for a form that is no longer out is not opened.
    assert verification_step("link_expired", form_at_hand=True) == "new_link"
    assert verification_step("valid", form_at_hand=True) == "none"
