"""Ports of src/lib/bookkeeping/handlers/__tests__/cancel-accruals-on-origin-reversal.test.ts (3 cases) and
unlearn-on-reversal.test.ts (19 cases), plus both consumers run by a real storno.

The TS recorded its reads from a Supabase mock. Here the bank row, the verifikat and the VAT registration are rows, and
api.bookkeeping.counterparty_templates.unlearn_counterparty_template is replaced, as the TS mocked it. "Reads nothing" is
a session any use of which fails the test.
"""

from collections.abc import Sequence
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import accruals_manual, counterparty_templates, engine, reversal_handlers
from api.bookkeeping.accruals_service import CancelSchedulesResult
from api.bookkeeping.reversal_handlers import (
  ACCRUAL_ORIGIN_REVERSAL_CONSUMER,
  UNLEARN_ON_REVERSAL_CONSUMER,
  cancel_accruals_on_origin_reversal,
  unlearn_on_correction,
  unlearn_reversed_bank_booking,
)
from api.events import bus as bus_module
from api.events.bus import EventBus
from api.events.consumers import subscribe_event_consumers
from api.events.types import JournalEntryCorrected, JournalEntryReversed, event
from api.tests.bookkeeping.counterparty_db import insert_template
from api.tests.bookkeeping.counterparty_fakes import fake_counterparty_owner_stubs
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs, insert_accounts
from api.tests.bookkeeping.journal_fixtures import Calls, replace
from api.tests.bookkeeping.reverse_entry_harness import insert_entry, replica
from api.tests.events.conftest import capture_log
from api.tests.fixtures.accounted_rows import make_journal_entry
from api.tests.fixtures.pg import Seeded, insert_transaction, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

type Line = tuple[str, float, float]


def rows(lines: Sequence[Line]) -> list[dict[str, Any]]:
  return [{"account_number": account, "debit_amount": debit, "credit_amount": credit} for account, debit, credit in lines]


class NoReads:
  def __getattr__(self, name: str) -> Any:
    raise AssertionError(f"the session was used: {name}")


NO_READS: Any = NoReads()

# ── cancelAccrualsOnOriginReversal ───────────────────────────────────────────────────────────────────────────────

COMPANY = "00000000-0000-0000-0000-00000000c001"


def reversed_event(source_type: str) -> JournalEntryReversed:
  return JournalEntryReversed(
    original_entry=make_journal_entry(id="origin-1", source_type=source_type),
    reversal_entry=make_journal_entry(id="storno-1", entry_date="2026-11-07", source_type="storno"),
    user_id="user-1",
    company_id=COMPANY,
  )


class TestCancelAccrualsOnOriginReversal:
  async def test_cancels_the_manual_plans_of_the_reversed_verifikat_stornoes_dated_as_the_storno(self, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = replace(monkeypatch, accruals_manual, "cancel_manual_schedules_for_origin", returns=CancelSchedulesResult(1, 3, 0))
    log = capture_log(monkeypatch, reversal_handlers)
    await cancel_accruals_on_origin_reversal(reversed_event("bank_transaction"), NO_READS)
    [(session, company_id, user_id, origin)] = calls.args
    assert session is NO_READS
    assert (str(company_id), user_id, origin) == (COMPANY, "user-1", "origin-1")
    assert calls.kwargs == [{"reversal_date": "2026-11-07"}]
    assert log.records == []

  async def test_reports_months_whose_storno_failed_as_an_error_nothing_retries_this_consumer(self, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, accruals_manual, "cancel_manual_schedules_for_origin", returns=CancelSchedulesResult(0, 1, 2))
    log = capture_log(monkeypatch, reversal_handlers)
    await cancel_accruals_on_origin_reversal(reversed_event("manual"), NO_READS)
    [record] = log.records
    assert (record["level"], record["msg"]) == ("error", "manual accrual months could not be reversed with their origin")
    assert (record["companyId"], record["originEntryId"], record["failedReversals"]) == (COMPANY, "origin-1", 2)

  async def test_skips_the_reversal_of_a_dissolution_or_a_storno_neither_is_a_plans_origin(self, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = replace(monkeypatch, accruals_manual, "cancel_manual_schedules_for_origin")
    await cancel_accruals_on_origin_reversal(reversed_event("accrual"), NO_READS)
    await cancel_accruals_on_origin_reversal(reversed_event("storno"), NO_READS)
    assert calls.args == []


# ── unlearn-on-reversal ──────────────────────────────────────────────────────────────────────────────────────────

BANK_TEXT = {"merchant_name": None, "original_description": "SKATTEVERKET BG 5050-1055", "description": "SKATTEVERKET"}
LINES = rows([("5890", 9780, 0), ("2641", 2445, 0), ("1930", 0, 12225)])


class Bank:
  """A company with the bank row BANK_TEXT, VAT registered unless told otherwise, and the calls of the unlearning."""

  def __init__(self, session: AsyncSession, s: Seeded, transaction_id: str, calls: Calls) -> None:
    self.session, self.s, self.transaction_id, self.calls = session, s, transaction_id, calls
    self.number = 0

  @property
  def company_id(self) -> str:
    return str(self.s.company_id)

  def entry(self, lines: list[dict[str, Any]], **over: Any) -> dict[str, Any]:
    return make_journal_entry(**{"id": str(uuid4()), "source_type": "bank_transaction", "source_id": self.transaction_id, "lines": lines, **over})

  async def stored(self, lines: Sequence[dict[str, Any]], source_type: str = "bank_transaction", correction_of_id: str | None = None) -> str:
    self.number += 1
    return await insert_entry(
      self.session,
      self.s,
      source_type,
      number=self.number,
      source_id=self.transaction_id if source_type == "bank_transaction" else None,
      correction_of_id=correction_of_id,
      lines=tuple(map(_key, lines)),
    )

  def unlearned(self) -> list[tuple[Any, ...]]:
    """(company, bank text, lines, registered) of each unlearning."""
    return [(str(company), transaction, sorted(map(_key, lines)), registered) for _, company, transaction, lines, registered in self.calls.args]


def _key(line: dict[str, Any]) -> Line:
  return line["account_number"], float(line["debit_amount"]), float(line["credit_amount"])


def taught(lines: list[dict[str, Any]]) -> list[Line]:
  return sorted(map(_key, lines))


@pytest_asyncio.fixture
async def bank(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Bank:
  s = await seed_company(session)
  transaction_id = str(await insert_transaction(session, s.company_id, s.user_id, description=BANK_TEXT["description"] or ""))
  await session.execute(
    text("UPDATE transactions SET original_description = :o WHERE id = CAST(:t AS uuid)"), {"o": BANK_TEXT["original_description"], "t": transaction_id}
  )
  await registered(session, s, True)
  return Bank(session, s, transaction_id, replace(monkeypatch, counterparty_templates, "unlearn_counterparty_template", returns="deactivated"))


async def registered(session: AsyncSession, s: Seeded, value: bool) -> None:
  await replica(session, "DELETE FROM company_settings WHERE company_id = :c", c=s.company_id)
  await replica(session, "INSERT INTO company_settings (company_id, user_id, vat_registered) VALUES (:c, :u, :v)", c=s.company_id, u=s.user_id, v=value)


class TestUnlearnReversedBankBooking:
  async def test_ignores_a_verifikat_that_did_not_book_a_bank_line(self, bank: Bank) -> None:
    entry = bank.entry(LINES, source_type="supplier_invoice_paid", source_id="si-1")
    assert await unlearn_reversed_bank_booking(NO_READS, bank.company_id, entry) is None
    assert bank.calls.args == []

  async def test_reads_the_bank_line_of_the_company_and_unlearns_with_the_reversed_lines(self, bank: Bank) -> None:
    assert await unlearn_reversed_bank_booking(bank.session, bank.company_id, bank.entry(LINES)) == "deactivated"
    assert bank.unlearned() == [(bank.company_id, BANK_TEXT, taught(LINES), True)]

  async def test_loads_the_lines_when_the_event_carried_none(self, bank: Bank) -> None:
    entry = make_journal_entry(id=await bank.stored(LINES), source_type="bank_transaction", source_id=bank.transaction_id)
    entry.pop("lines", None)
    await unlearn_reversed_bank_booking(bank.session, bank.company_id, entry)
    assert bank.unlearned() == [(bank.company_id, BANK_TEXT, taught(LINES), True)]

  async def test_passes_the_companys_vat_registration(self, bank: Bank) -> None:
    await registered(bank.session, bank.s, False)
    await unlearn_reversed_bank_booking(bank.session, bank.company_id, bank.entry(LINES))
    assert bank.unlearned() == [(bank.company_id, BANK_TEXT, taught(LINES), False)]

  async def test_does_nothing_when_the_bank_line_is_not_the_companys(self, bank: Bank) -> None:
    other = await seed_company(bank.session)
    assert await unlearn_reversed_bank_booking(bank.session, other.company_id, bank.entry(LINES)) is None
    assert bank.calls.args == []

  async def test_a_failed_bank_row_read_is_a_failure_not_no_bank_row(self, bank: Bank) -> None:
    await bank.session.execute(text("ALTER TABLE transactions RENAME TO transactions_gone"))
    with pytest.raises(RuntimeError, match="transaction read failed"):
      await unlearn_reversed_bank_booking(bank.session, bank.company_id, bank.entry(LINES))
    assert bank.calls.args == []

  async def test_a_failure_reaches_the_event_bus_as_an_error_the_reversal_stands(self, bank: Bank, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, counterparty_templates, "unlearn_counterparty_template", raises=RuntimeError("db down"))
    log = capture_log(monkeypatch, bus_module)
    await subscribed().emit(event(self.reversal(bank)), session=bank.session)
    [record] = [r for r in log.records if r["msg"] == "handler failed"]
    assert (record["eventType"], record["handler"]) == ("journal_entry.reversed", "unlearn-on-reversal")

  async def test_runs_on_every_journal_entry_reversed_once_registered(self, bank: Bank) -> None:
    await subscribed().emit(event(self.reversal(bank)), session=bank.session)
    assert bank.unlearned() == [(bank.company_id, BANK_TEXT, taught(LINES), True)]

  @staticmethod
  def reversal(bank: Bank) -> JournalEntryReversed:
    return JournalEntryReversed(
      original_entry=bank.entry(LINES), reversal_entry=make_journal_entry(source_type="storno"), user_id="user-1", company_id=bank.company_id
    )


def subscribed() -> EventBus:
  bus = EventBus()
  subscribe_event_consumers([UNLEARN_ON_REVERSAL_CONSUMER], bus)
  return bus


REVERSE_CHARGE = rows([("5420", 156.1, 0), ("4535", 156.1, 0), ("4598", 0, 156.1), ("2645", 39.03, 0), ("2614", 0, 39.03), ("1930", 0, 156.1)])
DOMESTIC_MOMS = rows([("5420", 124.88, 0), ("2641", 31.22, 0), ("1930", 0, 156.1)])


def on_account(lines: list[dict[str, Any]], old: str, new: str) -> list[dict[str, Any]]:
  return [{**line, "account_number": new} if line["account_number"] == old else dict(line) for line in lines]


class TestUnlearnOnCorrection:
  """A supplier with Swedish moms on its receipt was booked from its learned template as an EU reverse charge, the person
  corrected it with storno and rättelse, and the template kept proposing the reverse charge: correct_entry emits
  journal_entry.corrected, never journal_entry.reversed."""

  @staticmethod
  def corrected(bank: Bank, original: Any, corrected: Any, **over: Any) -> JournalEntryCorrected:
    return JournalEntryCorrected(
      original=bank.entry(original) if isinstance(original, list) else original,
      storno=make_journal_entry(source_type="storno"),
      corrected=bank.entry(corrected) if isinstance(corrected, list) else corrected,
      user_id="user-1",
      company_id=bank.company_id,
      **over,
    )

  async def test_a_correction_that_changed_the_moms_takes_back_what_the_original_booking_taught(self, bank: Bank) -> None:
    await unlearn_on_correction(self.corrected(bank, REVERSE_CHARGE, DOMESTIC_MOMS), bank.session)
    assert bank.unlearned() == [(bank.company_id, BANK_TEXT, taught(REVERSE_CHARGE), True)]

  async def test_a_correction_on_the_same_accounts_leaves_the_template_alone(self, bank: Bank) -> None:
    await unlearn_on_correction(self.corrected(bank, DOMESTIC_MOMS, [dict(line) for line in DOMESTIC_MOMS]), NO_READS)
    assert bank.calls.args == []

  async def test_loads_the_lines_of_either_verifikat_when_the_event_carried_none(self, bank: Bank) -> None:
    original = bank.entry([], id=await bank.stored(REVERSE_CHARGE))
    corrected = bank.entry([], id=await bank.stored(DOMESTIC_MOMS))
    await unlearn_on_correction(self.corrected(bank, original, corrected), bank.session)
    assert bank.unlearned() == [(bank.company_id, BANK_TEXT, taught(REVERSE_CHARGE), True)]

  async def correction_chain(self, bank: Bank, first_fix: list[dict[str, Any]], second_fix: list[dict[str, Any]]) -> tuple[JournalEntryCorrected, str]:
    """The event of a second correction, and the bank booking at the start of its chain."""
    booking = await bank.stored(REVERSE_CHARGE)
    fix = await bank.stored(first_fix, "correction", booking)
    original = bank.entry(first_fix, id=fix, source_type="correction", source_id=None, correction_of_id=booking)
    return self.corrected(bank, original, bank.entry(second_fix, source_type="correction", source_id=None)), booking

  async def test_a_second_correction_reaches_the_bank_booking_through_correction_of_id_and_takes_its_occurrence_back(self, bank: Bank) -> None:
    one_more = [{**line, **{side: line[side] + 1 for side in ("debit_amount", "credit_amount") if line[side]}} for line in REVERSE_CHARGE]
    payload, _ = await self.correction_chain(bank, one_more, DOMESTIC_MOMS)
    await unlearn_on_correction(payload, bank.session)
    assert bank.unlearned() == [(bank.company_id, BANK_TEXT, taught(REVERSE_CHARGE), True)]
    # The link is read when the event's entry does not carry it.
    del payload.original["correction_of_id"]
    await unlearn_on_correction(payload, bank.session)
    assert len(bank.calls.args) == 2

  async def test_a_second_correction_after_one_that_already_changed_the_kontering_takes_nothing_back_again(
    self, bank: Bank, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    payload, booking = await self.correction_chain(bank, DOMESTIC_MOMS, on_account(DOMESTIC_MOMS, "5420", "6540"))
    reads: list[tuple[str, str]] = []
    read = reversal_handlers._read

    async def recorded(session: AsyncSession, failure: str, sql: str, **params: Any) -> list[dict[str, Any]]:
      reads.append((failure.split(": ")[1], params["id"]))
      return await read(session, failure, sql, **params)

    monkeypatch.setattr(reversal_handlers, "_read", recorded)
    await unlearn_on_correction(payload, bank.session)
    # The walk reached the bank booking and compared against what it taught; without it the bank-identity check alone
    # would also unlearn nothing.
    assert reads == [("corrected verifikat read failed", booking), ("verifikat lines read failed", booking)]
    assert bank.calls.args == []

  async def test_a_correction_that_only_adds_lines_keeps_the_template(self, bank: Bank) -> None:
    without_basis = [line for line in REVERSE_CHARGE if line["account_number"] not in ("4535", "4598")]
    await unlearn_on_correction(self.corrected(bank, without_basis, REVERSE_CHARGE), NO_READS)
    assert bank.calls.args == []

  async def test_a_correction_that_adds_moms_to_a_booking_that_had_none_takes_the_occurrence_back(self, bank: Bank) -> None:
    without_moms = rows([("5420", 40.72, 0), ("1930", 0, 40.72)])
    non_eu = [*without_moms, *rows([("4531", 40.72, 0), ("4598", 0, 40.72), ("2645", 10.18, 0), ("2614", 0, 10.18)])]
    await unlearn_on_correction(self.corrected(bank, without_moms, non_eu), bank.session)
    assert bank.unlearned() == [(bank.company_id, BANK_TEXT, taught(without_moms), True)]

  async def test_a_correction_that_adds_lines_but_drops_a_taught_account_takes_the_occurrence_back(self, bank: Bank) -> None:
    other_cost = [*on_account(DOMESTIC_MOMS, "5420", "6540"), *rows([("3740", 0, 0.01)])]
    await unlearn_on_correction(self.corrected(bank, DOMESTIC_MOMS, other_cost), bank.session)
    assert bank.unlearned() == [(bank.company_id, BANK_TEXT, taught(DOMESTIC_MOMS), True)]

  async def test_a_correction_the_system_made_keeps_the_template(self, bank: Bank) -> None:
    clearing = rows([("2440", 156.1, 0), ("1930", 0, 156.1)])
    await unlearn_on_correction(self.corrected(bank, DOMESTIC_MOMS, clearing, keep_learned_templates=True), NO_READS)
    assert bank.calls.args == []

  async def test_runs_on_every_journal_entry_corrected_once_registered(self, bank: Bank) -> None:
    await subscribed().emit(event(self.corrected(bank, REVERSE_CHARGE, DOMESTIC_MOMS)), session=bank.session)
    assert bank.unlearned() == [(bank.company_id, BANK_TEXT, taught(REVERSE_CHARGE), True)]


async def test_a_real_storno_runs_both_consumers(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  import api.events.registry  # noqa: F401 (subscribes the consumers)

  assert ACCRUAL_ORIGIN_REVERSAL_CONSUMER.event_types == ("journal_entry.reversed",)
  fake_engine_owner_stubs(monkeypatch)
  fake_counterparty_owner_stubs(monkeypatch)
  accruals = replace(monkeypatch, accruals_manual, "cancel_manual_schedules_for_origin", returns=CancelSchedulesResult(0, 0, 0))
  s = await seed_company(session)
  await insert_accounts(session, s.company_id, s.user_id, "1930", "5420")
  template = await insert_template(
    session, s.company_id, counterparty_name="github", debit_account="5420", credit_account="1930", vat_treatment=None, vat_account=None, occurrence_count=1
  )
  transaction_id = str(await insert_transaction(session, s.company_id, s.user_id, description="GitHub"))
  entry_id = await insert_entry(session, s, "bank_transaction", source_id=transaction_id, lines=(("5420", 100, 0), ("1930", 0, 100)))

  storno = await engine.reverse_entry(session, str(s.company_id), str(s.user_id), entry_id, "2026-03-12")

  assert storno["status"] == "posted"
  assert [(args[3], kwargs) for args, kwargs in zip(accruals.args, accruals.kwargs, strict=True)] == [(entry_id, {"reversal_date": "2026-03-12"})]
  assert await scalar(session, "SELECT is_active FROM categorization_templates WHERE id = CAST(:id AS uuid)", id=template["id"]) is False
