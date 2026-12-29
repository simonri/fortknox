"""Port of src/lib/bolaget/capital/__tests__/contributions-changes.test.ts (14): aktieägartillskott and changes of aktiekapital.

Accounted mocked the engine, the tables and the deadlines; here the verifikat, the register rows, the reminders and the locked
period are real. What the owners of the aktiebok and of fritt eget kapital answer (corporate.api.02/04/05) is replaced."""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.service import is_bookkeeping_error
from api.corporate import people, share_register
from api.corporate.capital import deadlines, free_equity
from api.corporate.capital.capital_changes import book_capital_change, create_capital_change, load_capital_changes
from api.corporate.capital.contributions import create_shareholder_contribution, load_contributions
from api.corporate.capital.postings import CapitalPostingPeriodError
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.corporate.conftest import done, preview
from api.tests.fixtures.pg import Seeded, insert_cash_account, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class World:
  def __init__(self, session: AsyncSession, seeded: Seeded, anna: UUID) -> None:
    self.session, self.seeded, self.anna = session, seeded, str(anna)
    self.ctx = OperationContext(session=session, company_id=seeded.company_id, user_id=seeded.user_id, log=structlog.get_logger())
    self.free: dict[str, Any] = {"exceeds": False, "available": Decimal(1_000_000)}
    self.events: list[tuple[dict[str, Any], bool]] = []

  async def rows(self, sql: str, **params: Any) -> Sequence[Any]:
    return (await self.session.execute(text(sql), {"c": self.seeded.company_id, **params})).all()

  async def lines(self, entry_id: str) -> list[tuple[str, Decimal, Decimal]]:
    found = await self.rows(
      "SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY sort_order", e=UUID(entry_id)
    )
    return [(r.account_number, r.debit_amount, r.credit_amount) for r in found]

  async def posted(self) -> int:
    count: int = await scalar(self.session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=self.seeded.company_id)
    return count

  async def primary_bank_account(self, account: str) -> None:
    await self.session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
        VALUES (:u, :c, :a, 'Sparkonto', 1, 'asset', 'debit') ON CONFLICT DO NOTHING
      """),
      {"u": self.seeded.user_id, "c": self.seeded.company_id, "a": account},
    )
    await insert_cash_account(self.session, self.seeded.company_id, account, is_primary=True)

  async def lock(self) -> None:
    await self.session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": self.seeded.fiscal_period_id})

  async def reminders(self) -> list[tuple[str, str, bool]]:
    found = await self.rows("SELECT source_key, due_date, is_completed FROM deadlines WHERE company_id = :c ORDER BY due_date DESC")
    return [(r.source_key, r.due_date.isoformat(), r.is_completed) for r in found]

  async def contribute(self, **overrides: Any) -> OperationOutcome:
    input_ = {"holder": {"party_id": self.anna}, "promised_on": "2026-03-01", "amount": Decimal(50_000), "conditional": True, **overrides}
    return await create_shareholder_contribution(self.ctx, input_, dry_run=False)

  async def repay(self, original: str, *, dry_run: bool = False, **overrides: Any) -> OperationOutcome:
    input_ = {"kind": "repayment", "repays_contribution_id": original, "promised_on": "2026-10-01", "amount": Decimal(20_000), **overrides}
    return await create_shareholder_contribution(self.ctx, input_, dry_run=dry_run)

  async def change(self, kind: str, *, dry_run: bool = False, **overrides: Any) -> OperationOutcome:
    input_ = {"kind": kind, "decided_on": "2026-09-01", "decided_by": "extra_stamma", "share_count": 100, **overrides}
    return await create_capital_change(self.ctx, input_, dry_run=dry_run)

  async def nyemission(self) -> str:
    outcome = await self.change("nyemission", price_per_share=Decimal(1_000))
    change_id: str = outcome.data["capital_change_id"]
    return change_id

  async def book(self, change_id: str, step: str, on: str, *, dry_run: bool = False) -> OperationOutcome:
    return await book_capital_change(self.ctx, {"capital_change_id": change_id, "step": step, "date": on}, dry_run=dry_run)


@pytest_asyncio.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> World:
  seeded = await seed_company(session)
  await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": seeded.company_id})
  await session.execute(
    text("INSERT INTO company_settings (company_id, user_id, aktiekapital, antal_aktier) VALUES (:c, :u, 25000, 1000)"),
    {"c": seeded.company_id, "u": seeded.user_id},
  )
  owner = {"c": seeded.company_id, "u": seeded.user_id}
  anna = await scalar(session, "INSERT INTO parties (company_id, user_id, display_name, kind) VALUES (:c, :u, 'Anna Ek', 'person') RETURNING id", **owner)
  world = World(session, seeded, anna)

  async def load_register_parties(_session: Any, _company_id: UUID, ids: Sequence[str]) -> dict[str, Any]:
    return {world.anna: {"name": "Anna Ek"}} if world.anna in ids else {}

  async def ensure_register_party(_ctx: Any, _ref: Any) -> str:
    return world.anna

  async def register_share_event(_ctx: Any, input_: dict[str, Any], *, dry_run: bool) -> OperationOutcome:
    world.events.append((input_, dry_run))
    return preview({}) if dry_run else done({"share_register_event_id": "ev-1", "to_party_id": world.anna})

  async def check_free_equity(*_: Any) -> Any:
    return world.free

  monkeypatch.setattr(people, "load_register_parties", load_register_parties)
  monkeypatch.setattr(people, "ensure_register_party", ensure_register_party)
  monkeypatch.setattr(share_register, "register_share_event", register_share_event)
  monkeypatch.setattr(free_equity, "check_free_equity", check_free_equity)
  return world


def codes(outcome: OperationOutcome) -> list[str]:
  return [w["code"] for w in outcome.warnings]


class TestCreateShareholderContribution:
  async def test_books_a_villkorat_tillskott_d_bank_k_2093_on_the_utfastelse_and_records_it(self, world: World) -> None:
    outcome = await world.contribute()
    assert (outcome.ok, outcome.created, outcome.warnings) == (True, True, [])
    entry_id = outcome.data["journal_entry_id"]
    assert await world.lines(entry_id) == [("1930", 50_000, 0), ("2093", 0, 50_000)]
    ((entry_date, source_type, status, description),) = await world.rows(
      "SELECT entry_date, source_type, status, description FROM journal_entries WHERE company_id = :c"
    )
    assert (entry_date, source_type, status, description) == (date(2026, 3, 1), "manual", "posted", "Villkorat aktieägartillskott")
    (row,) = await load_contributions(world.ctx)
    assert {key: row[key] for key in ("id", "party_id", "kind", "conditional", "counter_account", "journal_entry_id", "status", "amount")} == {
      "id": outcome.data["shareholder_contribution_id"],
      "party_id": world.anna,
      "kind": "contribution",
      "conditional": True,
      "counter_account": "1930",
      "journal_entry_id": entry_id,
      "status": "booked",
      "amount": Decimal("50000.00"),
    }

  async def test_books_a_promised_unpaid_tillskott_against_1685_with_a_note(self, world: World) -> None:
    outcome = await world.contribute(holder={"name": "Anna Ek"}, amount=Decimal(10_000), conditional=None, counter_account="1685")
    assert codes(outcome) == ["CONTRIBUTION_PROMISED"]
    assert (await world.lines(outcome.data["journal_entry_id"]))[0] == ("1685", 10_000, 0)

  async def test_with_no_account_named_a_contribution_lands_on_the_primary_bank_account(self, world: World) -> None:
    await world.primary_bank_account("1931")
    outcome = await world.contribute()
    assert (await world.lines(outcome.data["journal_entry_id"]))[0] == ("1931", 50_000, 0)

  async def test_repays_a_villkorat_tillskott_d_2093_k_bank_warning_without_a_stamma_decision(self, world: World) -> None:
    original = (await world.contribute()).data["shareholder_contribution_id"]
    outcome = await world.repay(original)
    assert (outcome.ok, codes(outcome)) == (True, ["CONTRIBUTION_REPAYMENT_DECISION_MISSING"])
    assert await world.lines(outcome.data["journal_entry_id"]) == [("2093", 20_000, 0), ("1930", 0, 20_000)]
    decided = await world.repay(original, decided_by="arsstamma", decided_on="2026-05-01")
    assert codes(decided) == []

  async def test_refuses_to_repay_more_than_is_left_or_an_ovillkorat_tillskott(self, world: World) -> None:
    original = (await world.contribute()).data["shareholder_contribution_id"]
    assert (await world.repay(original, amount=Decimal(40_000))).ok
    refused = await world.repay(original, dry_run=True, decided_by="arsstamma", decided_on="2026-05-01")
    assert (refused.code, refused.details) == ("CONTRIBUTION_REPAYMENT_EXCEEDS", {"left": 10_000})
    assert refused.message_sv == "Det återstår 10000 kr av tillskottet att återbetala."
    ovillkorat = (await world.contribute(conditional=False)).data["shareholder_contribution_id"]
    assert (await world.repay(ovillkorat, dry_run=True, amount=Decimal(1))).code == "CONTRIBUTION_NOT_CONDITIONAL"

  async def test_lets_a_locked_period_refuse_the_posting_nothing_is_recorded(self, world: World) -> None:
    await world.lock()
    with pytest.raises(Exception) as raised:
      await world.contribute(amount=Decimal(1))
    assert is_bookkeeping_error(raised.value) or isinstance(raised.value, CapitalPostingPeriodError)
    assert await load_contributions(world.ctx) == []

  async def test_warns_past_the_free_equity_and_previews_without_writing(self, world: World) -> None:
    """No TS case: the spärr's warning and the dry run."""
    original = (await world.contribute()).data["shareholder_contribution_id"]
    world.free = {"exceeds": True, "available": Decimal("12.50")}
    before = await world.posted()
    outcome = await world.repay(original, dry_run=True, decided_by="arsstamma", decided_on="2026-05-01")
    assert outcome.dry_run
    assert outcome.preview["holder"] == {"party_id": world.anna, "name": "Anna Ek"}
    (warning,) = outcome.preview["warnings"]
    assert "(20000 kr)" in warning and "(12.5 kr)" in warning
    assert await world.posted() == before

  @pytest.mark.parametrize(
    ("overrides", "code"),
    [
      ({"promised_on": "2999-01-01"}, "BOLAGET_DATES_INVALID"),
      ({"amount": Decimal("0.004")}, "VALIDATION_ERROR"),
      ({"counter_account": "2440"}, "VALIDATION_ERROR"),
      ({"kind": "repayment"}, "VALIDATION_ERROR"),
      ({"kind": "repayment", "counter_account": "1685"}, "VALIDATION_ERROR"),
      ({"kind": "repayment", "repays_contribution_id": "00000000-0000-4000-8000-0000000c0c01"}, "CONTRIBUTION_NOT_FOUND"),
    ],
  )
  async def test_refuses_what_cannot_be_booked(self, world: World, overrides: dict[str, Any], code: str) -> None:
    """No TS case: the input rules."""
    assert (await world.contribute(**overrides)).code == code
    assert await world.posted() == 0

  async def test_names_the_verifikat_when_the_register_row_cannot_be_written(self, world: World) -> None:
    """No TS case: the verifikat stands, and the failure names it."""
    await refuse_writes(world.session, "shareholder_contributions")
    outcome = await world.contribute()
    ((entry_id,),) = await world.rows("SELECT id FROM journal_entries WHERE company_id = :c")
    assert (outcome.code, outcome.partial_posted_ids) == ("CONTRIBUTION_RECORD_FAILED", {"journal_entry_id": str(entry_id)})


class TestCreateCapitalChange:
  async def test_nyemission_overkurs_above_the_kvotvarde_the_allotment_into_the_aktiebok_the_6_month_deadline(self, world: World) -> None:
    outcome = await world.change("nyemission", price_per_share=Decimal(1_000), allotments=[{"party_id": world.anna, "share_count": 100}])
    assert outcome.ok
    change_id = outcome.data["capital_change_id"]
    assert outcome.data == {
      "capital_change_id": change_id,
      "kind": "nyemission",
      "share_capital_amount": 2_500,
      "premium_amount": 97_500,
      "share_register_event_ids": ["ev-1"],
    }
    assert [dry_run for _, dry_run in world.events] == [True, False]
    event = world.events[-1][0]
    assert {key: event[key] for key in ("kind", "event_date", "to_party_id", "share_count", "price_total", "created_via")} == {
      "kind": "nyemission",
      "event_date": "2026-09-01",
      "to_party_id": world.anna,
      "share_count": 100,
      "price_total": 100_000,
      "created_via": "app",
    }
    (row,) = await load_capital_changes(world.ctx)
    assert (row["kind"], row["share_capital_amount"], row["premium_amount"], row["status"]) == ("nyemission", 2_500, 97_500, "decided")
    assert row["allotments"] == [{"party_id": world.anna, "share_count": 100, "amount": 100_000, "share_register_event_id": "ev-1"}]
    assert await world.reminders() == [(f"bolaget:capital:{change_id}:registration", "2027-03-01", False)]
    assert await world.posted() == 0

  async def test_refuses_an_allotment_that_does_not_add_up_and_a_price_below_the_kvotvarde(self, world: World) -> None:
    short = [{"party_id": world.anna, "share_count": 99}]
    outcome = await world.change("nyemission", dry_run=True, price_per_share=Decimal(1_000), allotments=short)
    assert (outcome.code, outcome.message_sv) == ("VALIDATION_ERROR", "Tilldelningen (99 aktier) stämmer inte med emissionen (100 aktier).")
    outcome = await world.change("nyemission", dry_run=True, price_per_share=Decimal(10))
    assert (outcome.code, outcome.message_sv) == ("VALIDATION_ERROR", "Teckningskursen kan inte vara lägre än kvotvärdet.")

  async def test_minskning_the_4_month_filing_deadline_and_the_notice_to_the_holders(self, world: World) -> None:
    outcome = await world.change("minskning", decided_on="2026-06-30", purpose="aterbetalning")
    (row,) = await load_capital_changes(world.ctx)
    assert (row["kind"], row["share_capital_amount"], row["purpose"], row["target_account"]) == ("minskning", 2_500, "aterbetalning", "2890")
    key = f"bolaget:capital:{outcome.data['capital_change_id']}"
    assert await world.reminders() == [(f"{key}:registration", "2026-10-30", False), (f"{key}:notice", "2026-07-07", False)]

  async def test_an_entry_the_aktiebok_refuses_stops_the_change_and_names_what_was_entered(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """No TS case: the second allotment fails on the write."""
    answers = [preview({}), preview({}), done({"share_register_event_id": "ev-1", "to_party_id": world.anna})]
    answers.append(OperationOutcome(ok=False, code="SHARE_REGISTER_RANGE_TAKEN", details={"event_number": 3}))

    async def register_share_event(*_: Any, **__: Any) -> OperationOutcome:
      return answers.pop(0)

    monkeypatch.setattr(share_register, "register_share_event", register_share_event)
    half = {"party_id": world.anna, "share_count": 50}
    outcome = await world.change("nyemission", price_per_share=Decimal(1_000), allotments=[half, half])
    assert (outcome.code, outcome.details) == ("SHARE_REGISTER_RANGE_TAKEN", {"event_number": 3, "entered": ["ev-1"]})
    assert await load_capital_changes(world.ctx) == []

  async def test_a_failed_reminder_never_stops_the_change(self, world: World) -> None:
    """No TS case (deadlines.ts: "a reminder is a help, never the record")."""
    await refuse_writes(world.session, "deadlines")
    assert (await world.change("fondemission")).ok
    assert (await load_capital_changes(world.ctx))[0]["source_account"] == "2091"

  async def test_needs_a_kvotvarde_or_an_amount_and_a_purpose_for_a_minskning(self, world: World) -> None:
    """No TS case: the input rules."""
    assert (await world.change("minskning")).message_sv == "Ange ändamålet med minskningen."
    assert (await world.change("nyemission")).message_sv == "Ange teckningskursen per aktie."
    await world.session.execute(
      text("UPDATE company_settings SET aktiekapital = NULL, antal_aktier = NULL WHERE company_id = :c"), {"c": world.seeded.company_id}
    )
    assert (await world.change("fondemission")).code == "VALIDATION_ERROR"
    assert (await world.change("fondemission", share_count=0, share_capital_amount=Decimal(5_000))).ok


class TestBookCapitalChange:
  async def test_with_no_account_named_the_payment_lands_on_the_primary_bank_account(self, world: World) -> None:
    await world.primary_bank_account("1931")
    outcome = await world.book(await world.nyemission(), "payment", "2026-09-10")
    assert (await world.lines(outcome.data["journal_entry_id"]))[0][0] == "1931"

  async def test_books_the_payment_d_bank_k_2082_2097_then_the_registration_d_2082_k_2081(self, world: World) -> None:
    change_id = await world.nyemission()
    paid = await world.book(change_id, "payment", "2026-09-10")
    assert (paid.data["step"], paid.data["status"]) == ("payment", "decided")
    assert await world.lines(paid.data["journal_entry_id"]) == [("1930", 100_000, 0), ("2082", 0, 2_500), ("2097", 0, 97_500)]
    registered = await world.book(change_id, "registration", "2026-10-01")
    assert (registered.data["step"], registered.data["status"]) == ("registration", "registered")
    assert await world.lines(registered.data["journal_entry_id"]) == [("2082", 2_500, 0), ("2081", 0, 2_500)]
    (row,) = await load_capital_changes(world.ctx)
    assert (row["registered_on"], row["status"]) == ("2026-10-01", "registered")
    assert (row["payment_entry_id"], row["registration_entry_id"]) == (paid.data["journal_entry_id"], registered.data["journal_entry_id"])
    assert await world.reminders() == [(f"bolaget:capital:{change_id}:registration", "2027-03-01", True)]
    assert (await world.book(change_id, "registration", "2026-10-01")).details == {"status": "registered"}

  async def test_refuses_a_registration_before_the_payment(self, world: World) -> None:
    assert (await world.book(await world.nyemission(), "registration", "2026-10-01")).code == "CAPITAL_CHANGE_NOT_PAID"
    assert await world.posted() == 0

  async def test_books_a_fondemission_from_the_fund_and_a_minskning_out_of_2081(self, world: World) -> None:
    fond = (await world.change("fondemission", source_account="2097")).data["capital_change_id"]
    booked = await world.book(fond, "registration", "2026-10-01")
    assert await world.lines(booked.data["journal_entry_id"]) == [("2097", 2_500, 0), ("2081", 0, 2_500)]
    minskning = (await world.change("minskning", purpose="forlusttackning")).data["capital_change_id"]
    booked = await world.book(minskning, "registration", "2026-10-01")
    assert await world.lines(booked.data["journal_entry_id"]) == [("2081", 2_500, 0), ("2091", 0, 2_500)]

  async def test_lets_a_locked_period_refuse_the_registration_the_change_stays_decided(self, world: World) -> None:
    fond = (await world.change("fondemission")).data["capital_change_id"]
    await world.lock()
    with pytest.raises(Exception) as raised:
      await world.book(fond, "registration", "2026-10-01")
    assert is_bookkeeping_error(raised.value) or isinstance(raised.value, CapitalPostingPeriodError)
    (row,) = await load_capital_changes(world.ctx)
    assert (row["status"], row["registration_entry_id"]) == ("decided", None)

  async def test_refuses_dates_outside_the_decision_and_today_and_previews_without_writing(self, world: World) -> None:
    """No TS case: the date rules, the payment's own rules and the dry run."""
    change_id = await world.nyemission()
    assert (await world.book(change_id, "payment", "2026-08-31")).message_sv == "Datumet kan inte ligga före beslutet."
    assert (await world.book(change_id, "payment", "2999-01-01")).message_sv == "Datumet kan inte ligga i framtiden."
    assert (await world.book("00000000-0000-4000-8000-0000000cc001", "payment", "2026-09-10")).code == "CAPITAL_CHANGE_NOT_FOUND"
    shown = await world.book(change_id, "payment", "2026-09-10", dry_run=True)
    assert shown.preview["lines"][0] == {"account_number": "1930", "debit": 100_000, "credit": 0}
    assert await world.posted() == 0
    fond = (await world.change("fondemission")).data["capital_change_id"]
    assert (await world.book(fond, "payment", "2026-09-10")).message_sv == "Bara en nyemission betalas in."


class TestKu31Deadline:
  """syncKu31Deadline has no TS test of its own."""

  async def test_falls_on_31_january_the_year_after_once(self, world: World) -> None:
    for _ in range(2):
      await deadlines.sync_ku31_deadline(world.ctx, 2026)
    assert await world.reminders() == [("bolaget:ku31:2026", "2027-01-31", False)]

  async def test_is_left_to_the_kontrolluppgifter_deadline_when_that_is_on(self, world: World) -> None:
    await world.session.execute(text("UPDATE company_settings SET kontrolluppgifter_enabled = true WHERE company_id = :c"), {"c": world.seeded.company_id})
    await deadlines.sync_ku31_deadline(world.ctx, 2026)
    assert await world.reminders() == []
