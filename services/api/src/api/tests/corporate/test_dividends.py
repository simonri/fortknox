"""Port of src/lib/bolaget/capital/__tests__/dividends.test.ts (20): the dividend register's services. free-equity.ts has no TS
test of its own; TestCheckFreeEquity covers it.

Accounted mocked the engine, the trial balance, the tables and the deadlines; here the verifikat, the balances, the register rows,
the reminders and the locked period are real. The aktiebok and the people (corporate.api.04/05) and, outside TestCheckFreeEquity,
the fritt eget kapital answer what the TS mocks did."""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.service import is_bookkeeping_error
from api.corporate import people, share_register
from api.corporate.capital import dividends, free_equity, repository
from api.corporate.capital.dividends import (
  book_dividend,
  cancel_dividend,
  create_dividend,
  list_ledger_dividend_payouts,
  load_distributions,
  load_dividend,
  load_dividends,
  pay_dividend,
  record_ledger_dividend,
)
from api.corporate.capital.postings import CapitalPostingPeriodError
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.fixtures.accounted_opening_sql import use_accounted_opening_sql
from api.tests.fixtures.pg import Line, Seeded, insert_cash_account, insert_fiscal_period, insert_posted_journal_entry, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CLASS_A = "00000000-0000-4000-8000-0000000ca001"
MISSING = "00000000-0000-4000-8000-0000000d0001"
EQUITY_OK = {
  "basis": "balance_sheet",
  "fiscal_period_id": "fp-2025",
  "balance_date": "2025-12-31",
  "adopted_on": "2026-05-01",
  "free_equity": Decimal(500_000),
  "later_transfers": Decimal(0),
  "available": Decimal(500_000),
  "amount": Decimal(100_000),
  "exceeds": False,
}


def _party(party_id: str, name: str, **over: Any) -> dict[str, Any]:
  return {"party_id": party_id, "name": name, "kind": "person", "org_number": None, "personnummer_masked": None, **over}


@pytest.fixture(autouse=True)
def opening_balances(monkeypatch: pytest.MonkeyPatch) -> None:
  use_accounted_opening_sql(monkeypatch)


class World:
  def __init__(self, session: AsyncSession, seeded: Seeded, anna: UUID, bo: UUID) -> None:
    self.session, self.seeded, self.anna, self.bo = session, seeded, str(anna), str(bo)
    self.ctx = OperationContext(session=session, company_id=seeded.company_id, user_id=seeded.user_id, log=structlog.get_logger())
    self.equity: dict[str, Any] = dict(EQUITY_OK)
    self.equity_calls: list[tuple[str, Any, str | None]] = []
    self.holders = [(self.anna, 600), (self.bo, 400)]
    self.events: list[dict[str, Any]] = []
    self.avstamningsbolag = False
    self.asked: list[str | None] = []
    self.parties = {self.anna: _party(self.anna, "Anna Ek", personnummer_masked="XXXXXXXX-1234"), self.bo: _party(self.bo, "Bo Ek")}

  def register(self) -> dict[str, Any]:
    holders = [{"party_id": p, "by_class": [{"share_class_id": CLASS_A, "code": "A", "shares": n}]} for p, n in self.holders]
    return {"is_avstamningsbolag": self.avstamningsbolag, "events": self.events, "summary": {"holders": holders}, "parties": self.parties}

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

  async def ledger(self, voucher_number: int, debit: str, credit: str, amount: Decimal | int, **over: Any) -> str:
    lines = (Line(debit, debit_amount=amount), Line(credit, credit_amount=amount))
    return str(await insert_posted_journal_entry(self.session, self.seeded, voucher_number=voucher_number, lines=lines, **over))

  async def result_on_2098(self, amount: int = 400_000) -> None:
    await self.ledger(901, "1930", "2098", amount, entry_date=date(2026, 1, 2))

  async def reminders(self) -> list[tuple[str, str]]:
    found = await self.rows("SELECT source_key, due_date FROM deadlines WHERE company_id = :c ORDER BY source_key")
    return [(r.source_key, r.due_date.isoformat()) for r in found]

  async def create(self, *, dry_run: bool = False, **over: Any) -> OperationOutcome:
    input_ = {
      "decided_on": "2026-05-01",
      "decided_by": "arsstamma",
      "amount_per_share": Decimal(100),
      "payment_date": "2026-05-15",
      "prudence_confirmed": True,
      **over,
    }
    return await create_dividend(self.ctx, input_, dry_run=dry_run)

  async def decided(self, **over: Any) -> str:
    outcome = await self.create(**over)
    dividend_id: str = outcome.data["dividend_id"]
    return dividend_id

  async def book(self, dividend_id: str, *, dry_run: bool = False, **over: Any) -> OperationOutcome:
    return await book_dividend(self.ctx, {"dividend_id": dividend_id, **over}, dry_run=dry_run)

  async def booked(self) -> str:
    dividend_id = await self.decided()
    assert (await self.book(dividend_id, source_account="2098")).ok
    return dividend_id

  async def pay(self, dividend_id: str, *, dry_run: bool = False, **over: Any) -> OperationOutcome:
    return await pay_dividend(self.ctx, {"dividend_id": dividend_id, **over}, dry_run=dry_run)

  async def dividend(self, dividend_id: str) -> dict[str, Any]:
    row = await load_dividend(self.session, self.seeded.company_id, dividend_id)
    assert row is not None
    return row

  async def split(self, dividend_id: str) -> list[dict[str, Any]]:
    return (await load_distributions(self.session, self.seeded.company_id, [dividend_id])).get(dividend_id, [])


@pytest_asyncio.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> World:
  seeded = await seed_company(session)
  insert = "INSERT INTO parties (company_id, user_id, display_name, kind) VALUES (:c, :u, :n, 'person') RETURNING id"
  anna, bo = [await scalar(session, insert, c=seeded.company_id, u=seeded.user_id, n=name) for name in ("Anna Ek", "Bo Ek")]
  world = World(session, seeded, anna, bo)

  async def load_share_register_data(_ctx: Any, as_of: str | None = None) -> Any:
    world.asked.append(as_of)
    return world.register()

  async def ensure_register_party(_ctx: Any, ref: Any) -> str:
    return ref["party_id"] or world.bo

  async def load_register_parties(_session: Any, _company_id: UUID, ids: Sequence[str]) -> dict[str, Any]:
    return {i: world.parties[i] for i in ids}

  async def check_free_equity(_session: Any, _company_id: UUID, decided_on: str, amount: Any, *, exclude_dividend_id: str | None = None) -> Any:
    world.equity_calls.append((decided_on, amount, exclude_dividend_id))
    return world.equity

  monkeypatch.setattr(share_register, "load_share_register_data", load_share_register_data)
  monkeypatch.setattr(people, "ensure_register_party", ensure_register_party)
  monkeypatch.setattr(people, "load_register_parties", load_register_parties)
  monkeypatch.setattr(free_equity, "check_free_equity", check_free_equity)
  monkeypatch.setattr(dividends, "today_iso_stockholm", lambda: "2026-10-29")
  return world


def codes(outcome: OperationOutcome) -> list[str]:
  return [w["code"] for w in outcome.warnings]


class TestCreateDividend:
  async def test_previews_the_split_per_holder_from_the_aktiebok_on_the_decision_day_without_writing(self, world: World) -> None:
    outcome = await world.create(dry_run=True)
    assert outcome.ok
    assert outcome.dry_run
    shown = outcome.preview
    assert {key: shown[key] for key in ("record_date", "record_date_basis", "payment_date", "total_amount", "total_shares", "register_as_of")} == {
      "record_date": "2026-05-01",
      "record_date_basis": "decision_date",
      "payment_date": "2026-05-15",
      "total_amount": 100_000,
      "total_shares": 1000,
      "register_as_of": "2026-05-01",
    }
    assert shown["holders"] == [
      {"party_id": world.anna, "name": "Anna Ek", "kind": "person", "identity": "XXXXXXXX-1234", "share_count": 600, "amount": 60_000},
      {"party_id": world.bo, "name": "Bo Ek", "kind": "person", "identity": None, "share_count": 400, "amount": 40_000},
    ]
    # Bo has no personnummer: KU31 will need it.
    assert shown["warnings"] == ["En mottagare saknar personnummer. Lägg till det under Aktiebok innan kontrolluppgiften KU31 skapas."]
    assert world.asked == ["2026-05-01"]
    assert await load_dividends(world.session, world.seeded.company_id) == []
    assert await world.posted() == 0

  async def test_records_the_decision_and_one_distribution_per_holder_nothing_is_booked_yet(self, world: World) -> None:
    outcome = await world.create()
    assert (outcome.ok, outcome.created, outcome.data["status"], outcome.data["total_amount"]) == (True, True, "decided", 100_000)
    row = await world.dividend(outcome.data["dividend_id"])
    expected = {
      "company_id": str(world.seeded.company_id),
      "decided_on": "2026-05-01",
      "decided_by": "arsstamma",
      "origin": "register",
      "share_class_ids": None,
      "amount_per_share": 100,
      "total_amount": 100_000,
      "record_date": "2026-05-01",
      "payment_date": "2026-05-15",
      "status": "decided",
      "prudence_confirmed": True,
    }
    assert {key: row[key] for key in expected} == expected
    assert row["equity_check"] == {
      "basis": "balance_sheet",
      "balance_date": "2025-12-31",
      "adopted_on": "2026-05-01",
      "free_equity": 500_000,
      "later_transfers": 0,
      "available": 500_000,
      "exceeds": False,
    }
    assert await scalar(world.session, "SELECT created_by FROM dividends WHERE id = :d", d=UUID(row["id"])) == world.seeded.user_id
    assert await world.split(row["id"]) == [
      {"party_id": world.anna, "share_count": 600, "amount": 60_000, "by_class": [{"share_class_id": CLASS_A, "code": "A", "shares": 600}]},
      {"party_id": world.bo, "share_count": 400, "amount": 40_000, "by_class": [{"share_class_id": CLASS_A, "code": "A", "shares": 400}]},
    ]
    assert await world.posted() == 0

  async def test_reads_the_register_on_the_betalningsdag_when_that_day_decides(self, world: World) -> None:
    await world.create(record_date_basis="payment_date", dry_run=True)
    assert world.asked == ["2026-05-15"]

  async def test_warns_above_the_fritt_eget_kapital_and_an_extra_stamma_adds_the_registration_deadline(self, world: World) -> None:
    world.equity |= {"available": Decimal("50000.50"), "exceeds": True}
    outcome = await world.create(decided_by="extra_stamma")
    assert outcome.ok
    assert codes(outcome) == ["DIVIDEND_EXCEEDS_FREE_EQUITY", "DIVIDEND_HOLDER_IDENTITY_MISSING", "DIVIDEND_EXTRA_STAMMA_REGISTRATION"]
    assert "Utdelningen (100000 kr) överstiger det fria egna kapitalet som finns kvar (50000.5 kr)" in outcome.warnings[0]["message_sv"]
    assert await world.reminders() == [(f"bolaget:dividend:{outcome.data['dividend_id']}:registration", "2026-05-01")]

  async def test_refuses_a_dividend_stated_both_ways_one_dated_ahead_and_one_without_holders(self, world: World) -> None:
    assert (await world.create(total_amount=Decimal(5), dry_run=True)).code == "VALIDATION_ERROR"
    assert (await world.create(amount_per_share=None, dry_run=True)).code == "VALIDATION_ERROR"
    assert (await world.create(decided_on="2026-11-01", payment_date="2026-11-01", dry_run=True)).code == "BOLAGET_DATES_INVALID"
    assert (await world.create(payment_date="2026-04-01", dry_run=True)).code == "BOLAGET_DATES_INVALID"
    assert (await world.create(record_date_basis="other", dry_run=True)).message_sv == "Ange vilken dag som avgör vem som får utdelningen."
    world.holders = []
    assert (await world.create(dry_run=True)).code == "DIVIDEND_NO_HOLDERS"
    world.avstamningsbolag = True
    assert (await world.create(dry_run=True)).code == "SHARE_REGISTER_AVSTAMNINGSBOLAG"

  async def test_warns_about_the_day_that_decides_and_what_could_not_be_checked(self, world: World) -> None:
    """No TS case: the rest of the warnings, and a total split over named classes."""
    world.events = [{"kind": "overlatelse", "event_date": "2026-05-15"}]
    world.equity |= {"adopted_on": None}
    ahead = await world.create(payment_date="2026-12-01", record_date_basis="payment_date", prudence_confirmed=None, dry_run=True)
    assert world.asked == ["2026-10-29"]
    assert [w.split(" ")[0] for w in ahead.preview["warnings"]] == ["Avstämningen", "Aktier", "Inget", "Bekräfta", "En"]
    world.events = [{"kind": "overlatelse", "event_date": "2026-05-01"}, {"kind": "anteckning", "event_date": "2026-05-10"}]
    world.equity |= {"basis": "unavailable"}
    outcome = await world.create(amount_per_share=None, total_amount=Decimal(100), share_class_ids=[CLASS_A, CLASS_A])
    assert codes(outcome) == ["DIVIDEND_EQUITY_UNCHECKED", "DIVIDEND_HOLDER_IDENTITY_MISSING"]
    row = await world.dividend(outcome.data["dividend_id"])
    assert (row["share_class_ids"], row["amount_per_share"], row["total_amount"]) == ([CLASS_A], None, 100)


class TestBookDividend:
  async def test_posts_d_2098_k_2898_on_the_decision_day_freezes_the_split_and_marks_it_booked(self, world: World) -> None:
    await world.result_on_2098()
    dividend_id = await world.decided()
    world.holders = [(world.anna, 700), (world.bo, 300)]
    outcome = await world.book(dividend_id)
    entry_id = outcome.data["decision_entry_id"]
    assert outcome.data == {
      "dividend_id": dividend_id,
      "status": "booked",
      "decision_entry_id": entry_id,
      "source_account": "2098",
      "total_amount": 100_000,
    }
    assert await world.lines(entry_id) == [("2098", 100_000, 0), ("2898", 0, 100_000)]
    ((entry_date, source_type, status, description),) = await world.rows(
      "SELECT entry_date, source_type, status, description FROM journal_entries WHERE id = :e", e=UUID(entry_id)
    )
    assert (entry_date, source_type, status, description) == (date(2026, 5, 1), "manual", "posted", "Beslutad utdelning 2026-05-01")
    row = await world.dividend(dividend_id)
    assert (row["status"], row["source_account"], row["decision_entry_id"], row["equity_check"]["exceeds"]) == ("booked", "2098", entry_id, False)
    # The split as booked is the register's of now.
    assert [(r["party_id"], r["amount"]) for r in await world.split(dividend_id)] == [(world.anna, 70_000), (world.bo, 30_000)]
    assert await world.reminders() == [("bolaget:ku31:2026", "2027-01-31")]
    assert world.equity_calls[-1] == ("2026-05-01", 100_000, dividend_id)

  async def test_books_from_2091_when_2098_does_not_hold_the_amount(self, world: World) -> None:
    await world.result_on_2098(10)
    # What reached 2098 after the decision day does not count.
    await world.ledger(902, "1930", "2098", 400_000, entry_date=date(2026, 5, 2))
    outcome = await world.book(await world.decided(), dry_run=True)
    assert (outcome.dry_run, outcome.preview["source_account"]) == (True, "2091")
    assert outcome.preview["lines"][0] == {"account_number": "2091", "debit": 100_000, "credit": 0}

  async def test_refuses_a_dividend_above_the_fritt_eget_kapital_and_books_nothing(self, world: World) -> None:
    """ABL 17:3."""
    dividend_id = await world.decided()
    world.equity |= {"available": Decimal("99999.99"), "exceeds": True}
    outcome = await world.book(dividend_id)
    assert (outcome.ok, outcome.code, outcome.details["available"]) == (False, "DIVIDEND_EXCEEDS_FREE_EQUITY", Decimal("99999.99"))
    assert await world.posted() == 0
    assert (await world.dividend(dividend_id))["status"] == "decided"

  async def test_lets_the_engine_refuse_a_locked_period_the_refusal_surfaces_and_the_claim_is_released(self, world: World) -> None:
    dividend_id = await world.decided()
    await world.session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": world.seeded.fiscal_period_id})
    with pytest.raises(Exception) as raised:
      await world.book(dividend_id, source_account="2098")
    assert is_bookkeeping_error(raised.value) or isinstance(raised.value, CapitalPostingPeriodError)
    row = await world.dividend(dividend_id)
    assert (row["status"], row["decision_entry_id"]) == ("decided", None)
    assert await world.posted() == 0

  async def test_posts_nothing_when_another_approval_claimed_the_dividend_first(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    dividend_id = await world.decided()
    insert_distributions = repository.insert_distributions

    async def claimed_after(session: AsyncSession, company_id: UUID, id_: str, rows: Any) -> None:
      await insert_distributions(session, company_id, id_, rows)
      await session.execute(text("UPDATE dividends SET status = 'booked', source_account = '2091' WHERE id = :d"), {"d": UUID(id_)})

    monkeypatch.setattr(repository, "insert_distributions", claimed_after)
    assert (await world.book(dividend_id)).code == "DIVIDEND_STATUS_INVALID"
    assert await world.posted() == 0

  async def test_refuses_when_no_open_fiscal_year_holds_the_decision_day(self, world: World) -> None:
    dividend_id = await world.decided(decided_on="2025-05-01", payment_date="2025-05-15")
    with pytest.raises(CapitalPostingPeriodError) as raised:
      await world.book(dividend_id, source_account="2091")
    assert raised.value.code == "CAPITAL_NO_OPEN_PERIOD"
    assert await world.posted() == 0
    # Without a year there is no 2098 to look at either.
    assert (await world.book(dividend_id, dry_run=True)).preview["source_account"] == "2091"

  async def test_refuses_a_dividend_that_is_not_decided_and_one_that_does_not_exist(self, world: World) -> None:
    outcome = await world.book(await world.booked(), dry_run=True)
    assert (outcome.code, outcome.details) == ("DIVIDEND_STATUS_INVALID", {"status": "booked"})
    assert (await world.book(MISSING, dry_run=True)).code == "DIVIDEND_NOT_FOUND"

  async def test_names_the_verifikat_when_the_dividend_cannot_be_marked(self, world: World) -> None:
    """No TS case: the verifikat stands, and the failure names it."""
    dividend_id = await world.decided()
    await refuse_writes(world.session, "dividends", column="decision_entry_id")
    outcome = await world.book(dividend_id)
    ((entry_id,),) = await world.rows("SELECT id FROM journal_entries WHERE company_id = :c")
    assert (outcome.code, outcome.partial_posted_ids) == ("DIVIDEND_UPDATE_FAILED", {"decision_entry_id": str(entry_id)})


class TestPayDividend:
  async def test_posts_d_2898_k_bank_on_the_betalningsdag_and_marks_it_paid(self, world: World) -> None:
    dividend_id = await world.booked()
    outcome = await world.pay(dividend_id)
    entry_id = outcome.data["payout_entry_id"]
    assert outcome.data == {"dividend_id": dividend_id, "status": "paid", "payout_entry_id": entry_id, "paid_on": "2026-05-15", "linked": False}
    assert await world.lines(entry_id) == [("2898", 100_000, 0), ("1930", 0, 100_000)]
    ((entry_date, description),) = await world.rows("SELECT entry_date, description FROM journal_entries WHERE id = :e", e=UUID(entry_id))
    assert (entry_date, description) == (date(2026, 5, 15), "Utbetald utdelning (beslut 2026-05-01)")
    row = await world.dividend(dividend_id)
    assert (row["status"], row["paid_on"], row["payout_entry_id"]) == ("paid", "2026-05-15", entry_id)
    assert (await world.pay(dividend_id)).details == {"status": "paid"}

  async def test_with_no_account_named_the_payout_leaves_the_primary_bank_account(self, world: World) -> None:
    await world.session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
        VALUES (:u, :c, '1931', 'Sparkonto', 1, 'asset', 'debit') ON CONFLICT DO NOTHING
      """),
      {"u": world.seeded.user_id, "c": world.seeded.company_id},
    )
    await insert_cash_account(world.session, world.seeded.company_id, "1931", is_primary=True)
    outcome = await world.pay(await world.booked())
    assert [account for account, *_ in await world.lines(outcome.data["payout_entry_id"])] == ["2898", "1931"]

  async def test_links_a_payout_already_booked_from_the_bank_instead_of_booking_another(self, world: World) -> None:
    dividend_id = await world.booked()
    entry_id = await world.ledger(50, "2898", "1930", 100_000, entry_date=date(2026, 5, 16))
    before = await world.posted()
    outcome = await world.pay(dividend_id, journal_entry_id=entry_id, paid_on="2026-05-16")
    assert outcome.data == {"dividend_id": dividend_id, "status": "paid", "payout_entry_id": entry_id, "paid_on": "2026-05-16", "linked": True}
    assert outcome.warnings == []
    assert await world.posted() == before
    assert (await world.dividend(dividend_id))["payout_entry_id"] == entry_id

  async def test_refuses_a_link_to_a_verifikat_that_does_not_debit_2898(self, world: World) -> None:
    dividend_id = await world.booked()
    other = await world.ledger(50, "5010", "1930", 100_000)
    credited = (await world.dividend(dividend_id))["decision_entry_id"]
    for entry_id in (other, credited, str(uuid4())):
      assert (await world.pay(dividend_id, journal_entry_id=entry_id)).code == "DIVIDEND_PAYOUT_ENTRY_INVALID"

  async def test_refuses_a_payout_dated_ahead(self, world: World) -> None:
    dividend_id = await world.booked()
    assert (await world.pay(dividend_id, paid_on="2026-12-01", dry_run=True)).code == "BOLAGET_DATES_INVALID"
    assert (await world.pay(dividend_id, paid_on="2026-04-30", dry_run=True)).message_sv == "Utbetalningen kan inte ligga före beslutet."

  async def test_previews_the_payout_and_a_link_that_does_not_cover_the_dividend(self, world: World) -> None:
    """No TS case: the dry runs, and the warning of a partial payout."""
    dividend_id = await world.booked()
    shown = (await world.pay(dividend_id, bank_account="1940", dry_run=True)).preview
    assert shown["lines"][1] == {"account_number": "1940", "debit": 0, "credit": 100_000}
    entry_id = await world.ledger(50, "2898", "1930", Decimal("99999.50"))
    shown = (await world.pay(dividend_id, journal_entry_id=entry_id, dry_run=True)).preview
    assert (shown["debit_2898"], shown["link_entry_id"]) == (Decimal("99999.50"), entry_id)
    assert shown["warnings"] == ["Verifikatet debiterar 2898 med 99999.5 kr, utdelningen är 100000 kr. Kontrollera att hela utdelningen är utbetald."]
    assert (await world.dividend(dividend_id))["status"] == "booked"

  async def test_a_locked_period_leaves_the_dividend_booked(self, world: World) -> None:
    """No TS case: the payout's claim is released as the decision's is."""
    dividend_id = await world.booked()
    await world.session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": world.seeded.fiscal_period_id})
    with pytest.raises(Exception) as raised:
      await world.pay(dividend_id)
    assert is_bookkeeping_error(raised.value) or isinstance(raised.value, CapitalPostingPeriodError)
    row = await world.dividend(dividend_id)
    assert (row["status"], row["paid_on"], row["payout_entry_id"]) == ("booked", None, None)


class TestCancelDividend:
  async def test_cancels_a_decided_dividend_only(self, world: World) -> None:
    dividend_id = await world.decided()
    outcome = await cancel_dividend(world.ctx, dividend_id)
    assert outcome.data == {"dividend_id": dividend_id, "status": "cancelled"}
    assert (await world.dividend(dividend_id))["status"] == "cancelled"
    assert (await cancel_dividend(world.ctx, await world.booked())).code == "DIVIDEND_STATUS_INVALID"
    assert (await cancel_dividend(world.ctx, MISSING)).code == "DIVIDEND_NOT_FOUND"


class TestRecordLedgerDividend:
  """Who received a dividend paid before the aktiebok."""

  def _input(self, world: World, entry_id: str, **over: Any) -> dict[str, Any]:
    recipients = [{"party_id": world.anna, "amount": Decimal(30_000)}, {"name": "Bo Ek", "amount": Decimal(20_000)}]
    paid = {"decided_on": "2026-04-20", "decided_by": "arsstamma", "paid_on": "2026-04-30", "payout_entry_id": entry_id}
    return {**paid, "recipients": recipients, **over}

  async def test_records_recipients_against_the_2898_payout_already_booked_and_books_nothing(self, world: World) -> None:
    entry_id = await world.ledger(7, "2898", "1930", 50_000, entry_date=date(2026, 4, 30), description="Utdelning")
    await world.ledger(8, "2091", "2898", 50_000, entry_date=date(2026, 4, 20))
    listed = await list_ledger_dividend_payouts(world.session, world.seeded.company_id, 2026)
    assert listed == [{"journal_entry_id": entry_id, "voucher": "A7", "entry_date": "2026-04-30", "description": "Utdelning", "amount": 50_000}]
    assert await list_ledger_dividend_payouts(world.session, world.seeded.company_id, 2025) == []

    outcome = await record_ledger_dividend(world.ctx, self._input(world, entry_id), dry_run=False)
    assert (outcome.ok, outcome.created) == (True, True)
    assert outcome.data == {
      "dividend_id": outcome.data["dividend_id"],
      "status": "paid",
      "total_amount": 50_000,
      "record_date": "2026-04-20",
      "payment_date": "2026-04-30",
      "distributions": [{"party_id": world.anna, "share_count": 0, "amount": 30_000}, {"party_id": world.bo, "share_count": 0, "amount": 20_000}],
    }
    row = await world.dividend(outcome.data["dividend_id"])
    expected = {
      "origin": "ledger",
      "total_amount": 50_000,
      "payment_date": "2026-04-30",
      "status": "paid",
      "paid_on": "2026-04-30",
      "payout_entry_id": entry_id,
    }
    assert {key: row[key] for key in expected} == expected
    assert [(r["party_id"], r["amount"], r["by_class"]) for r in await world.split(row["id"])] == [(world.anna, 30_000, []), (world.bo, 20_000, [])]
    assert await world.posted() == 2
    assert await world.reminders() == [("bolaget:ku31:2026", "2027-01-31")]
    # The payout is now the register's.
    assert await list_ledger_dividend_payouts(world.session, world.seeded.company_id, 2026) == []

  async def test_refuses_recipients_that_do_not_add_up_to_the_payout(self, world: World) -> None:
    entry_id = await world.ledger(7, "2898", "1930", 60_000)
    outcome = await record_ledger_dividend(world.ctx, self._input(world, entry_id), dry_run=True)
    assert (outcome.code, outcome.details) == ("DIVIDEND_RECIPIENTS_MISMATCH", {"recipients_total": 50_000, "payout": 60_000})
    assert outcome.message_sv == "Mottagarnas belopp (50000 kr) stämmer inte med utbetalningen på 2898 (60000 kr)."

  async def test_refuses_what_cannot_be_a_payout_to_its_recipients(self, world: World) -> None:
    """No TS case: the input rules and the dry run."""
    entry_id = await world.ledger(7, "2898", "1930", 50_000)

    async def record(*, dry_run: bool = True, **over: Any) -> OperationOutcome:
      return await record_ledger_dividend(world.ctx, self._input(world, entry_id, **over), dry_run=dry_run)

    assert (await record(paid_on="2026-04-19")).code == "BOLAGET_DATES_INVALID"
    assert (await record(paid_on="2026-10-30")).code == "BOLAGET_DATES_INVALID"
    assert (await record(recipients=[])).code == "DIVIDEND_NO_HOLDERS"
    assert (await record(payout_entry_id=str(uuid4()))).code == "DIVIDEND_PAYOUT_ENTRY_INVALID"
    negative = [{"party_id": world.anna, "amount": Decimal(50_001)}, {"party_id": world.bo, "amount": Decimal(-1)}]
    assert (await record(recipients=negative)).message_sv == "Varje mottagare ska ha ett belopp över noll."
    twice = [{"party_id": world.bo, "amount": Decimal(25_000)}, {"name": "Bo Ek", "amount": Decimal(25_000)}]
    assert (await record(recipients=twice, dry_run=False)).message_sv == "Samma mottagare finns med två gånger."
    shown = (await record()).preview
    assert shown["recipients"][1] == {"party_id": None, "name": "Bo Ek", "amount": 20_000}
    assert await load_dividends(world.session, world.seeded.company_id) == []


class TestCheckFreeEquity:
  """checkFreeEquity (free-equity.ts) has no TS test of its own."""

  @pytest_asyncio.fixture
  async def seeded(self, session: AsyncSession) -> Seeded:
    return await seed_company(session)

  async def _year_2025(self, session: AsyncSession, seeded: Seeded, *, books: bool = True) -> UUID:
    year = {"period_start": date(2025, 1, 1), "period_end": date(2025, 12, 31), "name": "2025"}
    period_id = await insert_fiscal_period(session, seeded.user_id, seeded.company_id, **year)  # type: ignore[arg-type]
    if books:
      lines = (Line("1930", debit_amount=175_000), Line("2081", credit_amount=25_000), Line("2091", credit_amount=100_000), Line("2097", credit_amount=50_000))
      entry = {"voucher_number": 1, "entry_date": date(2025, 6, 1), "fiscal_period_id": period_id}
      await insert_posted_journal_entry(session, seeded, lines=lines, **entry)  # type: ignore[arg-type]
    return period_id

  async def _dividend(self, session: AsyncSession, seeded: Seeded, amount: int, decided_on: str, status: str = "decided") -> str:
    return await repository.insert_dividend(
      session,
      seeded.company_id,
      decided_on=date.fromisoformat(decided_on),
      decided_by="arsstamma",
      total_amount=Decimal(amount),
      record_date=date.fromisoformat(decided_on),
      record_date_basis="decision_date",
      payment_date=date.fromisoformat(decided_on),
      status=status,
    )

  async def _change(self, session: AsyncSession, seeded: Seeded, amount: int, source: str, *, kind: str = "fondemission", status: str = "decided") -> None:
    await repository.insert_capital_change(
      session,
      seeded.company_id,
      kind=kind,
      decided_on=date(2026, 3, 1),
      decided_by="arsstamma",
      share_count=0,
      share_capital_amount=Decimal(amount),
      source_account=source,
      status=status,
    )

  async def test_is_unavailable_without_an_earlier_year_or_its_bookkeeping(self, session: AsyncSession, seeded: Seeded) -> None:
    unavailable = {
      "basis": "unavailable",
      "fiscal_period_id": None,
      "balance_date": None,
      "adopted_on": None,
      "free_equity": None,
      "later_transfers": 0,
      "available": None,
      "amount": 100,
      "exceeds": False,
    }
    assert await free_equity.check_free_equity(session, seeded.company_id, "2026-05-01", 100) == unavailable
    empty = await self._year_2025(session, seeded, books=False)
    # The year must have ended before the decision.
    assert (await free_equity.check_free_equity(session, seeded.company_id, "2025-12-31", 100))["balance_date"] is None
    assert await free_equity.check_free_equity(session, seeded.company_id, "2026-05-01", 100) == {
      **unavailable,
      "fiscal_period_id": str(empty),
      "balance_date": "2025-12-31",
    }

  async def test_compares_with_what_later_transfers_left_of_the_balance_sheet(self, session: AsyncSession, seeded: Seeded) -> None:
    period_id = await self._year_2025(session, seeded)
    own = await self._dividend(session, seeded, 90_000, "2026-05-01")
    await self._dividend(session, seeded, 30_000, "2026-02-01")
    await self._dividend(session, seeded, 7_000, "2026-02-01", "cancelled")
    await self._dividend(session, seeded, 7_000, "2025-12-31")
    await self._change(session, seeded, 10_000, "2091")
    await self._change(session, seeded, 5_000, "2097")
    await self._change(session, seeded, 7_000, "2086")
    await self._change(session, seeded, 7_000, "2091", status="cancelled")

    async def check(amount: str) -> free_equity.FreeEquityCheck:
      return await free_equity.check_free_equity(session, seeded.company_id, "2026-05-01", Decimal(amount), exclude_dividend_id=own)

    assert await check("105000") == {
      "basis": "balance_sheet",
      "fiscal_period_id": str(period_id),
      "balance_date": "2025-12-31",
      "adopted_on": None,
      "free_equity": 150_000,
      "later_transfers": 45_000,
      "available": 105_000,
      "amount": 105_000,
      "exceeds": False,
    }
    assert (await check("105000.01"))["exceeds"]
    # Without the exclusion the dividend itself is a later transfer.
    assert (await free_equity.check_free_equity(session, seeded.company_id, "2026-05-01", 1))["available"] == 15_000

  async def test_answers_the_arsstamma_date_of_the_balance_sheet(self, session: AsyncSession, seeded: Seeded) -> None:
    period_id = await self._year_2025(session, seeded)
    await session.execute(
      text("INSERT INTO arsredovisning_narratives (company_id, fiscal_period_id, agm_date) VALUES (:c, :p, '2026-04-28')"),
      {"c": seeded.company_id, "p": period_id},
    )
    assert (await free_equity.check_free_equity(session, seeded.company_id, "2026-05-01", 1))["adopted_on"] == "2026-04-28"
