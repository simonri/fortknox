"""The commit side bulk-book.ts and bulk_book_transactions gained at f55bc8614 that Accounted's route tests mock: what a
link records on its rows, the booking review question, the guard's verdicts, the best-effort steps after the booking. No
TS file of its own; the pg suites of the RPC are banking.tests.05's."""

from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.models.user import User
from api.reconciliation import voucher_bank_link
from api.tests.banking.categorize_fakes import insert_row
from api.tests.banking.conftest import fetch_row
from api.tests.banking.test_bulk_book_staging_checks import World
from api.tests.banking.test_bulk_book_staging_checks import world as world
from api.transactions import booking_duplicate
from api.transactions.bulk_book import run_bulk_book_duplicate_guard
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FEES = [
  {"account_number": "6570", "debit_amount": 100, "credit_amount": 0, "currency": "SEK"},
  {"account_number": "1930", "debit_amount": 0, "credit_amount": 100, "currency": "SEK"},
]


async def review_rule(world: World) -> None:
  await insert_row(world.session, "booking_review_rules", company_id=world.company, rule_id=uuid4(), version=1, accounts=["6570"], created_by=world.user.id)


class TestWhatALinkRecords:
  async def test_every_linked_row_records_manual_and_who_confirmed_it(self, world: World) -> None:
    rows = [await world.tx(-40), await world.tx(-60)]
    je = await world.entry([("6570", 100, 0), ("1930", 0, 100)])
    outcome = await world.run(rows, dry_run=False, existing_journal_entry_id=je)
    assert outcome.ok, outcome
    for row in rows:
      stored = await fetch_row(world.session, "transactions", UUID(row))
      assert (stored["journal_entry_id"], stored["reconciliation_method"], stored["is_business"]) == (None, "manual", True)
    bases = await world.session.execute(text("SELECT link_basis FROM transaction_voucher_links WHERE journal_entry_id = CAST(:je AS uuid)"), {"je": je})
    assert bases.scalars().all() == ["user_confirmed", "user_confirmed"]

  async def test_a_row_put_back_on_the_verifikat_booked_from_it_records_no_method(self, world: World) -> None:
    # PH 194: the link restores the row's own booking, which koppla bort must not undo.
    row = await world.tx(-5000)
    je = await world.booked_from(row)
    outcome = await world.run([row], dry_run=False, existing_journal_entry_id=je)
    assert outcome.ok, outcome
    stored = await fetch_row(world.session, "transactions", UUID(row))
    assert (str(stored["journal_entry_id"]), stored["reconciliation_method"], stored["link_basis"]) == (je, None, "user_confirmed")


class TestBookingReviewRules:
  """A row a rule matches is booked on its own from its review: refused with BOOKING_REVIEW_BULK_REFUSED."""

  async def test_a_new_samlingsverifikat_asks_the_rules_in_the_dry_run_too(self, world: World) -> None:
    await world.accounts("1930", "6570")
    await review_rule(world)
    row = await world.tx(-100)
    for dry_run in (True, False):
      outcome = await world.run([row], dry_run=dry_run, entry_description="Avgifter", manual_lines=FEES)
      assert (outcome.ok, outcome.code, outcome.details) == (False, "BOOKING_REVIEW_BULK_REFUSED", {"transaction_ids": [row]})
    assert await world.state() == (0, 0)

  async def test_a_link_asks_them_for_a_key_and_not_for_a_person(self, world: World) -> None:
    await review_rule(world)
    row = await world.tx(-100)
    je = await world.entry([("6570", 100, 0), ("1930", 0, 100)])

    async def link() -> Any:
      return await world.run([row], dry_run=False, existing_journal_entry_id=je)

    refused = await run_with_actor(CommitActor("api_key", "Agent"), link)
    assert (refused.ok, refused.code) == (False, "BOOKING_REVIEW_BULK_REFUSED")
    assert (await run_with_actor(CommitActor("user"), link)).ok


class TestDuplicateGuardVerdicts:
  async def test_says_how_each_row_was_let_through(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = {"journal_entry_id": str(uuid4()), "transaction_id": None}
    answers: dict[str, Any] = {"clear": None, "booked": candidate, "down": RuntimeError("down")}
    recorded: list[str] = []

    async def detect(_session: Any, _company: Any, target: Any, _exclusions: Any) -> Any:
      answer = answers[target["id"]]
      if isinstance(answer, Exception):
        raise answer
      return answer

    async def record(_session: Any, _company: Any, _user: Any, tx_id: str, _payload: Any) -> None:
      recorded.append(tx_id)

    monkeypatch.setattr(booking_duplicate, "detect_booking_duplicate", detect)
    monkeypatch.setattr(booking_duplicate, "booking_target", lambda tx: tx)
    monkeypatch.setattr(booking_duplicate, "dismissal_payload", lambda *_args: {})
    monkeypatch.setattr(booking_duplicate, "record_duplicate_dismissal", record)

    async def guard(ids: list[str], *, force: bool, record_dismissal: bool = True) -> dict[str, Any]:
      return await run_bulk_book_duplicate_guard(
        session,
        company,
        user.id,
        [{"id": i} for i in ids],
        tx_ids=ids,
        existing_journal_entry_id=None,
        force=force,
        record_dismissal=record_dismissal,
        via="test",
        log=structlog.get_logger("test"),
      )

    assert await guard(["clear", "down"], force=False) == {"ok": True, "verdicts": {"clear": {"kind": "clear"}, "down": {"kind": "detection_failed"}}}
    refused = await guard(["clear", "booked"], force=False)
    assert (refused["ok"], refused["code"], refused["details"]["transaction_id"]) == (False, "TRANSACTION_BOOK_POSSIBLE_DUPLICATE", "booked")
    assert await guard(["booked"], force=True, record_dismissal=False) == {"ok": True, "verdicts": {}}
    assert recorded == []
    forced = await guard(["clear", "booked", "down"], force=True)
    assert forced["verdicts"] == {"clear": {"kind": "clear"}, "booked": {"kind": "forced", **candidate}, "down": {"kind": "detection_failed"}}
    assert recorded == ["booked"]


async def test_a_failed_meeting_with_the_other_accounts_never_fails_the_booking(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
  async def broken(*_args: Any) -> None:
    raise RuntimeError("matcher down")

  monkeypatch.setattr(voucher_bank_link, "link_other_account_rows", broken)
  await world.accounts("1930", "6570")
  outcome = await world.run([await world.tx(-100)], dry_run=False, entry_description="Avgifter", manual_lines=FEES)
  assert outcome.ok, outcome
  assert await world.state() == (1, 1)


class TestBankLegRoom:
  """GitHub #3507: rows may only take what other rows leave of the verifikat's bank leg."""

  async def test_rows_do_not_take_a_bank_leg_other_rows_already_hold(self, world: World) -> None:
    je = await world.entry([("6570", 100, 0), ("1930", 0, 100)])
    first = await world.tx(-100)
    assert (await world.run([first], dry_run=False, existing_journal_entry_id=je)).ok
    before = await world.state()
    second, third = await world.tx(-40), await world.tx(-60)
    outcome = await world.run([second, third], dry_run=False, existing_journal_entry_id=je)
    assert (outcome.ok, outcome.code) == (False, "VOUCHER_BANK_LEG_CONSUMED")
    details = outcome.details
    assert {k: float(details[k]) for k in ("tx_sum", "booked", "held", "remaining")} == {"tx_sum": -100, "booked": -100, "held": -100, "remaining": 0}
    assert (details["journal_entry_id"], details["voucher_number"], details["account"]) == (je, 31, "1930")
    assert "A-31" in outcome.message_sv and "1930" in outcome.message_sv
    assert await world.state() == before
