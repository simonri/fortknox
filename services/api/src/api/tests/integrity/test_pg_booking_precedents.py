"""Port of tests/pg/booking-precedents.pg.test.ts: booking_precedents (migration 20261123193100) and its index
idx_transactions_booked_counterparty_key (20261123193000).

The function answers, for the counterparty texts handed in, the newest booked bank rows of one company with the same
counterparty key and the lines of the verifikat that books each. Verified here: the key and the text it is read from
(merchant name, else original description, else description), parity of the key with normalize_counterparty_name, a
text that names no one, posted and non-storno verifikat only, the date window, newest first with the per-counterparty
cap, the settlement ledger, the company filter on its own and for a session, and that the planner reads the rows off
the index.

booking_precedents is python_service; its port is api.transactions.booking_precedent.booking_precedents, a stub until
banking.api.18 ports booking-precedent.ts, so every case that calls it is needs_stub. The index (kept SQL with
normalize_counterparty_key, 0007_platform_schema_02) is checked as written. RLS on transactions for a session
(withUserContext) is the CompanyScoped hook, the call under `company_scope` (PLAN 4.2); the index case reads the
plans of the statements the port runs through auto_explain, the method of api.tests.fixtures.nested_plans. The TS's
beforeAll world is the `world` fixture, built in each test's transaction. Dropped under PLAN 4.1 step 4: 'is granted
to signed-in users and the service role, not to anonymous callers' (EXECUTE grants; no SQL function or roles).
"""

import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.counterparty_templates import names_counterparty, normalize_counterparty_name
from api.companies.scoping import company_scope
from api.tests.fixtures.nested_plans import PlanNode
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  commit_checks,
  insert_cash_account,
  insert_draft_journal_entry,
  insert_lines,
  insert_posted_bank_journal_entry,
  seed_company,
)
from api.transactions.booking_precedent import booking_precedents
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NEEDS_PORT = pytest.mark.needs_stub("api.transactions.booking_precedent.booking_precedents")

FROM = date(2026, 4, 1)
DEFAULT_ROW_LINES = (Line("5420", debit_amount=500), Line("1930", credit_amount=500))


@dataclass(frozen=True, slots=True)
class Booked:
  transaction_id: str
  entry_id: str


@dataclass
class World:
  a: Seeded
  b: Seeded
  newest: Booked
  middle: Booked
  oldest: Booked
  before_window: Booked
  on_card: Booked
  foreign: Booked
  storno_row: str
  draft_row: str


class Vouchers:
  """The TS's module-level nextVoucher counter."""

  def __init__(self) -> None:
    self.next = 1

  def take(self) -> int:
    number = self.next
    self.next += 1
    return number


async def insert_bank_row(
  session: AsyncSession,
  company: Seeded,
  *,
  row_date: date,
  amount: int = -500,
  merchant_name: str | None = None,
  original_description: str | None = None,
  description: str = "Bank row",
  journal_entry_id: UUID | None = None,
  cash_account_id: UUID | None = None,
) -> UUID:
  transaction_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO transactions
        (id, company_id, user_id, currency, amount, date, description,
         journal_entry_id, merchant_name, category, original_description, cash_account_id)
      VALUES (:id, :c, :u, 'SEK', :amount, :date, :description, :je, :merchant, 'uncategorized', :original, :cash)
    """),
    {
      "id": transaction_id,
      "c": company.company_id,
      "u": company.user_id,
      "amount": amount,
      "date": row_date,
      "description": description,
      "je": journal_entry_id,
      "merchant": merchant_name,
      "original": original_description,
      "cash": cash_account_id,
    },
  )
  return transaction_id


async def book_row(
  session: AsyncSession,
  vouchers: Vouchers,
  company: Seeded,
  *,
  row_date: date,
  merchant_name: str | None = None,
  original_description: str | None = None,
  description: str = "Bank row",
  cash_account_id: UUID | None = None,
  lines: Sequence[Line] = DEFAULT_ROW_LINES,
) -> Booked:
  """A bank row booked by a posted verifikat of its own, in one call."""
  transaction_id = await insert_bank_row(
    session,
    company,
    row_date=row_date,
    merchant_name=merchant_name,
    original_description=original_description,
    description=description,
    cash_account_id=cash_account_id,
  )
  entry_id = await insert_posted_bank_journal_entry(
    session, company, transaction_id=transaction_id, voucher_number=vouchers.take(), lines=lines, entry_date=row_date
  )
  await session.execute(text("UPDATE transactions SET journal_entry_id = :e WHERE id = :t"), {"t": transaction_id, "e": entry_id})
  return Booked(str(transaction_id), str(entry_id))


async def row_on_unposted_entry(session: AsyncSession, vouchers: Vouchers, company: Seeded, name: str, row_date: date, as_: str) -> str:
  """A bank row pointing at a verifikat that is not a live booking: a draft, or a posted storno."""
  entry_id = await insert_draft_journal_entry(session, company, entry_date=row_date, voucher_number=vouchers.take() if as_ == "storno" else 0)
  await insert_lines(session, entry_id, (Line("6110", debit_amount=500), Line("1930", credit_amount=500)))
  # The row goes on before the entry is a storno: the pointer guard refuses the write afterwards and leaves the rows
  # that already have it.
  transaction_id = await insert_bank_row(session, company, row_date=row_date, merchant_name=name, journal_entry_id=entry_id)
  if as_ == "storno":
    await session.execute(text("UPDATE journal_entries SET source_type = 'storno', status = 'posted' WHERE id = :id"), {"id": entry_id})
    await commit_checks(session)
  return str(transaction_id)


@pytest_asyncio.fixture
async def world(session: AsyncSession) -> World:
  vouchers = Vouchers()
  a = await seed_company(session)
  b = await seed_company(session)

  # One counterparty of company A, written three ways the key folds together.
  oldest = await book_row(session, vouchers, a, row_date=date(2026, 4, 10), merchant_name="Nordverk AB")
  middle = await book_row(
    session,
    vouchers,
    a,
    row_date=date(2026, 5, 10),
    original_description="NORDVERK AB 2026-05-09",
    description="Renamed by a person",
    lines=(Line("6110", debit_amount=400), Line("2641", debit_amount=100), Line("1930", credit_amount=500)),
  )
  newest = await book_row(session, vouchers, a, row_date=date(2026, 6, 10), description="Nordverk")
  # Dated before the window.
  before_window = await book_row(session, vouchers, a, row_date=date(2026, 3, 10), merchant_name="Nordverk AB")
  # Never a live booking of the counterparty.
  storno_row = await row_on_unposted_entry(session, vouchers, a, "Nordverk AB", date(2026, 6, 12), "storno")
  draft_row = await row_on_unposted_entry(session, vouchers, a, "Nordverk AB", date(2026, 6, 13), "draft")

  # The merchant name decides the key where a row has one.
  await book_row(session, vouchers, a, row_date=date(2026, 6, 1), merchant_name="Sydkraft", original_description="Nordverk AB", description="Nordverk AB")

  # A text that names no one, booked.
  await book_row(session, vouchers, a, row_date=date(2026, 6, 2), original_description="INTERNET BET 4", description="INTERNET BET 4")

  # A row on a cash account with a ledger of its own.
  cash_account_id = await insert_cash_account(session, a.company_id, "1940")
  on_card = await book_row(
    session,
    vouchers,
    a,
    row_date=date(2026, 6, 3),
    merchant_name="Vattenverket",
    cash_account_id=cash_account_id,
    lines=(Line("5020", debit_amount=500), Line("1940", credit_amount=500)),
  )

  # The same counterparty, booked by another company.
  foreign = await book_row(
    session, vouchers, b, row_date=date(2026, 6, 11), merchant_name="Nordverk AB", lines=(Line("4010", debit_amount=500), Line("1930", credit_amount=500))
  )
  return World(a, b, newest, middle, oldest, before_window, on_card, foreign, storno_row, draft_row)


async def precedents(session: AsyncSession, company_id: UUID, names: list[str], from_date: date = FROM, per_counterparty: int | None = None) -> dict[str, Any]:
  if per_counterparty is None:
    return await booking_precedents(session, company_id, names, from_date)
  return await booking_precedents(session, company_id, names, from_date, per_counterparty)


def transaction_ids(bookings: list[dict[str, Any]]) -> list[str]:
  return [str(r["transaction_id"]) for r in bookings]


def lines_of(booking: dict[str, Any]) -> list[dict[str, Any]]:
  return [{"account": line["account"], "debit": line["debit"], "credit": line["credit"]} for line in booking["lines"]]


@NEEDS_PORT
class TestBookingPrecedents:
  async def test_answers_the_booked_rows_of_the_counterparty_key_newest_first_with_the_lines_of_each_verifikat(
    self, session: AsyncSession, world: World
  ) -> None:
    w = world
    out = await precedents(session, w.a.company_id, ["Nordverk AB"])

    assert out["names"] == {"Nordverk AB": "nordverk"}
    assert list(out["bookings"]) == ["nordverk"]
    assert transaction_ids(out["bookings"]["nordverk"]) == [w.newest.transaction_id, w.middle.transaction_id, w.oldest.transaction_id]
    first = out["bookings"]["nordverk"][0]
    assert {k: str(v) if k in ("transaction_id", "journal_entry_id", "date") else v for k, v in first.items() if k != "lines"} == {
      "transaction_id": w.newest.transaction_id,
      "date": "2026-06-10",
      "amount": -500,
      "journal_entry_id": w.newest.entry_id,
      "settlement_ledger": None,
    }
    assert lines_of(first) == [{"account": "5420", "debit": 500, "credit": 0}, {"account": "1930", "debit": 0, "credit": 500}]
    assert lines_of(out["bookings"]["nordverk"][1]) == [
      {"account": "6110", "debit": 400, "credit": 0},
      {"account": "2641", "debit": 100, "credit": 0},
      {"account": "1930", "debit": 0, "credit": 500},
    ]

  async def test_leaves_out_a_row_dated_before_the_window_on_a_draft_or_on_a_storno(self, session: AsyncSession, world: World) -> None:
    w = world
    ids = transaction_ids((await precedents(session, w.a.company_id, ["Nordverk AB"]))["bookings"]["nordverk"])
    assert w.before_window.transaction_id not in ids
    assert w.storno_row not in ids
    assert w.draft_row not in ids

    # The window is the caller's date: an earlier one takes the older row in.
    wider = transaction_ids((await precedents(session, w.a.company_id, ["Nordverk AB"], date(2026, 3, 1)))["bookings"]["nordverk"])
    assert wider == [w.newest.transaction_id, w.middle.transaction_id, w.oldest.transaction_id, w.before_window.transaction_id]

  async def test_keys_the_texts_handed_in_the_way_it_keys_the_stored_rows(self, session: AsyncSession, world: World) -> None:
    texts = ["Nordverk AB", "NORDVERK AB 2026-05-09", "Nordverk", "BANKGIRO Nordverk AB"]
    out = await precedents(session, world.a.company_id, texts)

    for raw in texts:
      assert names_counterparty(raw) is True
      assert out["names"][raw] == normalize_counterparty_name(raw)
    # Several texts, one key: its bookings are answered once.
    assert set(out["names"].values()) == {"nordverk"}
    assert list(out["bookings"]) == ["nordverk"]
    assert len(out["bookings"]["nordverk"]) == 3

  async def test_reads_a_stored_row_by_its_merchant_name_before_its_other_texts(self, session: AsyncSession, world: World) -> None:
    out = await precedents(session, world.a.company_id, ["Sydkraft", "Nordverk AB"])
    assert len(out["bookings"]["sydkraft"]) == 1
    # The row whose descriptions say Nordverk is Sydkraft's, by its merchant name.
    assert len(out["bookings"]["nordverk"]) == 3

  async def test_has_no_key_for_a_text_that_names_no_one_or_one_too_short(self, session: AsyncSession, world: World) -> None:
    out = await precedents(session, world.a.company_id, ["INTERNET BET 4", "A", "", "Okänd Motpart"])
    assert names_counterparty("INTERNET BET 4") is False
    assert out["names"] == {"Okänd Motpart": normalize_counterparty_name("Okänd Motpart")}
    assert out["bookings"] == {}

  async def test_answers_empty_for_no_texts(self, session: AsyncSession, world: World) -> None:
    assert await precedents(session, world.a.company_id, []) == {"names": {}, "bookings": {}}

  async def test_answers_at_most_the_asked_number_of_rows_per_counterparty_the_newest(self, session: AsyncSession, world: World) -> None:
    w = world
    out = await precedents(session, w.a.company_id, ["Nordverk AB"], FROM, 2)
    assert transaction_ids(out["bookings"]["nordverk"]) == [w.newest.transaction_id, w.middle.transaction_id]
    # Never fewer than one, never more than fifty.
    assert len((await precedents(session, w.a.company_id, ["Nordverk AB"], FROM, 0))["bookings"]["nordverk"]) == 1
    assert len((await precedents(session, w.a.company_id, ["Nordverk AB"], FROM, 5000))["bookings"]["nordverk"]) == 3

  async def test_names_the_ledger_of_the_rows_own_cash_account(self, session: AsyncSession, world: World) -> None:
    out = await precedents(session, world.a.company_id, ["Vattenverket"])
    bookings = out["bookings"]["vattenverket"]
    assert len(bookings) == 1
    assert str(bookings[0]["transaction_id"]) == world.on_card.transaction_id
    assert bookings[0]["settlement_ledger"] == "1940"

  async def test_answers_only_the_rows_of_the_company_asked_for(self, session: AsyncSession, world: World) -> None:
    w = world
    of_a = transaction_ids((await precedents(session, w.a.company_id, ["Nordverk AB"]))["bookings"]["nordverk"])
    assert w.foreign.transaction_id not in of_a

    of_b = await precedents(session, w.b.company_id, ["Nordverk AB", "Vattenverket"])
    assert transaction_ids(of_b["bookings"]["nordverk"]) == [w.foreign.transaction_id]
    assert [line["account"] for line in of_b["bookings"]["nordverk"][0]["lines"]] == ["4010", "1930"]
    assert "vattenverket" not in of_b["bookings"]

  async def test_a_member_reads_their_own_company_and_nothing_of_another(self, session: AsyncSession, world: World) -> None:
    w = world
    async with company_scope(session, w.a.user_id, w.a.company_id):
      own = await booking_precedents(session, w.a.company_id, ["Nordverk AB"], FROM)
    assert len(own["bookings"]["nordverk"]) == 3
    assert len(own["bookings"]["nordverk"][0]["lines"]) == 2

    async with company_scope(session, w.a.user_id, w.a.company_id):
      other = await booking_precedents(session, w.b.company_id, ["Nordverk AB"], FROM)
    assert other["bookings"] == {}


def index_names(node: PlanNode) -> list[str]:
  raw = cast(dict[str, Any], node)
  own = [raw["Index Name"]] if "Index Name" in raw else []
  return own + [name for child in node.get("Plans", []) for name in index_names(child)]


async def function_indexes(session: AsyncSession, call: Callable[[], Awaitable[Any]]) -> list[str]:
  """The indexes in the plans of the statements a call runs: auto_explain reports each to the client as a NOTICE (the
  pattern of scale-indexes.pg.test.ts). Sequential scans, bitmap scans and sorts are priced out, so the plan shows what
  an index can do for the statement, not what is cheapest on a nearly empty table. Runs in a savepoint rolled back."""
  connection = await session.connection()
  driver = (await connection.get_raw_connection()).driver_connection
  assert driver is not None
  notices: list[str] = []

  def on_notice(_conn: Any, message: Any) -> None:
    if message.message:
      notices.append(message.message)

  driver.add_log_listener(on_notice)
  savepoint = await session.begin_nested()
  try:
    for setting in ("enable_seqscan = off", "enable_bitmapscan = off", "enable_sort = off"):
      await session.execute(text(f"SET LOCAL {setting}"))
    await session.execute(text("LOAD 'auto_explain'"))
    for setting in ("log_min_duration = 0", "log_nested_statements = on", "log_format = json", "log_level = notice"):
      await session.execute(text(f"SET LOCAL auto_explain.{setting}"))
    await call()
  finally:
    await savepoint.rollback()
    driver.remove_log_listener(on_notice)
  return [name for message in notices if '"Plan"' in message for name in index_names(json.loads(message[message.index("{") :])["Plan"])]


class TestIdxTransactionsBookedCounterpartyKey:
  async def test_is_a_valid_index_on_the_key_expression_of_the_booked_rows(self, session: AsyncSession) -> None:
    rows = (
      await session.execute(
        text("""
          SELECT pg_get_indexdef(i.indexrelid) AS definition, i.indisvalid AS valid FROM pg_index i
          WHERE i.indexrelid = 'public.idx_transactions_booked_counterparty_key'::regclass
        """)
      )
    ).all()
    assert len(rows) == 1
    assert rows[0].valid is True
    assert "normalize_counterparty_key(" in rows[0].definition
    assert "journal_entry_id IS NOT NULL" in rows[0].definition

  @NEEDS_PORT
  async def test_serves_the_functions_read_of_the_booked_rows(self, session: AsyncSession) -> None:
    indexes = await function_indexes(
      session, lambda: booking_precedents(session, UUID("00000000-0000-4000-8000-000000000001"), ["Nordverk AB", "Sydkraft"], FROM)
    )
    assert "idx_transactions_booked_counterparty_key" in indexes
