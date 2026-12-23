"""Port of tests/pg/posting-parity.pg.test.ts: the posting port, step 1. Booking output does not change.

The pilot producer (createTransactionJournalEntry, reached from the two doors that book a bank line: categorize_transaction
and the ingest auto-booking) is driven through scripted flows on a freshly seeded company, once per POSTING_EVENTS
setting. Each flow books one verifikat; the test dumps it normalised (series, number, date, description, source type,
status and every line) and asserts that

  1. the dump with POSTING_EVENTS=off equals the committed fixture (tests/fixtures/posting-parity.fixture.json), taken
     before the port existed, and
  2. the dump with POSTING_EVENTS=shadow equals the dump with it off, while shadow records one bank.categorized event per
     posting, linked to its verifikat;
  3. a failed event or link write under shadow still posts, and under strict stops the posting before a voucher number
     is drawn.

The TS's PostgREST shim and its grammar assertion have no counterpart: the doors run on the test's session.

What runs now: the categorize flows with POSTING_EVENTS off, split halves whose dump equals the fixture's (representation
waits for category-mapping.ts, bookkeeping.delta.18). The posting port's mode is bookkeeping.api.18's, and the ingest door
is ported at the previous pin (banking.delta.08 brings it to the pin). The ingest flow alone is kept as a split half with
POSTING_EVENTS off: its dump equals the fixture's
ingest flow but for the voucher number (the series' first here, A 9 after the eight categorize flows in the whole case),
and it writes no business event. The half waits on a defect of the engine port: create_journal_entry serializes
bank_booking_context with json.dumps(default=str), so the Decimal amount the ingest door reads becomes a JSON string and
enforce_bank_booking_context refuses the commit (BANK_BOOKING_CONTEXT_INVALID, FOLLOWUPS). With that serialized as a
number the half passes.
"""

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.journal_rpc import detect_voucher_gaps
from api.tests.fixtures.pg import scalar, seed_company
from api.tests.port_manifest import behind_pin
from api.transactions import categorize_core
from api.transactions.ingest import ingest_transactions
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity.fixture.json"
USER = CommitActor(type="user")

POSTING_MODE = "api.bookkeeping.posting_mode.posting_events_mode"
# banking.delta.08 brings the ingest door to the pin: its auto-booking posting through the port with its event.
INGEST_AT_PIN = "files:src/lib/transactions/ingest.ts"
# The engine port writes a Decimal bank_booking_context amount as a JSON string, which the pinned schema refuses
# (FOLLOWUPS); every flow's commit reaches it.
BANK_CONTEXT_AMOUNT = "api.bookkeeping.engine.create_journal_entry"

REPRESENTATION = "categorize: representation with an audit note"


@dataclass(frozen=True)
class Row:
  date: str
  description: str
  amount: float
  currency: str | None = None
  amount_sek: float | None = None
  exchange_rate: float | None = None
  merchant_name: str | None = None


@dataclass(frozen=True)
class Flow:
  """One scripted booking through a real door: `input` is categorize_transaction's, None for the ingest door; `event`
  is the business event shadow mode records (its category and its rule source)."""

  name: str
  row: Row
  input: dict[str, Any] | None
  category: str | None
  mapping_source: str


FLOWS: list[Flow] = [
  Flow(
    "categorize: expense category with 25 % moms",
    Row("2026-03-14", "Programvarulicens", -1250),
    {"is_business": True, "category": "expense_software", "vat_treatment": "standard_25"},
    "expense.software",
    "se.category-mapping",
  ),
  Flow(
    "categorize: income category with 25 % moms",
    Row("2026-03-20", "Konsultuppdrag mars", 10000),
    {"is_business": True, "category": "income_services", "vat_treatment": "standard_25"},
    "income.services",
    "se.category-mapping",
  ),
  Flow("categorize: private", Row("2026-04-02", "Privat inköp", -500), {"is_business": False}, "owner.transfer", "se.category-mapping"),
  Flow(
    "categorize: catalog template, EU reverse charge",
    Row("2026-04-10", "SaaS EU abonnemang", -899),
    {"is_business": True, "template_id": "it_saas_eu"},
    "expense.software",
    "se.booking-template",
  ),
  Flow(
    "categorize: catalog template, premises rent",
    Row("2026-05-01", "Hyra maj", -8000),
    {"is_business": True, "template_id": "premises_rent"},
    "expense.office",
    "se.booking-template",
  ),
  Flow(
    "categorize: foreign currency row",
    Row("2026-05-12", "Hotel Berlin", -100, currency="EUR", amount_sek=-1150.25, exchange_rate=11.5025),
    {"is_business": True, "category": "expense_travel"},
    "expense.travel",
    "se.category-mapping",
  ),
  Flow(
    "categorize: representation with an audit note",
    Row("2026-06-03", "Restaurang Lunch", -640),
    {"is_business": True, "category": "expense_representation", "notes": "Deltagare: kund A och B. Syfte: projektmöte"},
    "expense.representation",
    "se.category-mapping",
  ),
  Flow(
    "categorize: dated before the first fiscal year (pre-FY clamp)",
    Row("2025-12-20", "Bankavgift december", -45),
    {"is_business": True, "category": "expense_bank_fees"},
    "expense.bank_fees",
    "se.category-mapping",
  ),
  Flow(
    "ingest: auto-booked by a confident mapping rule",
    Row("2026-06-20", "TELIA SVERIGE AB", -499, merchant_name="Telia"),
    None,
    None,
    "mapping-rule",
  ),
]
INGEST_FLOWS = [flow for flow in FLOWS if flow.input is None]


def fixture() -> list[dict[str, Any]]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


async def insert_row(session: AsyncSession, company_id: UUID, user_id: UUID, row: Row) -> str:
  tx_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO transactions
        (id, company_id, user_id, date, description, amount, currency, amount_sek, exchange_rate, merchant_name, category)
      VALUES (:id, :c, :u, CAST(CAST(:d AS text) AS date), :desc, :amount, :currency, :amount_sek,
              CAST(CAST(:rate AS text) AS numeric), :merchant, 'uncategorized')
    """),
    {
      "id": tx_id,
      "c": company_id,
      "u": user_id,
      "d": row.date,
      "desc": row.description,
      "amount": row.amount,
      "currency": row.currency or "SEK",
      "amount_sek": row.amount_sek,
      "rate": None if row.exchange_rate is None else str(row.exchange_rate),
      "merchant": row.merchant_name,
    },
  )
  return str(tx_id)


# Amounts are dumped through trim_scale: the engine stores js_round2's Decimal, whose from_double keeps an integral
# double's '.0' ('499.0' where Accounted stores '499', FOLLOWUPS); the value is the same.
DUMP_SQL = """
  SELECT je.voucher_series, je.voucher_number, je.entry_date::text AS entry_date, je.description,
         je.source_type, je.status,
         coalesce((
           SELECT jsonb_agg(jsonb_build_object(
                    'account_number', l.account_number,
                    'debit_amount', trim_scale(l.debit_amount)::text,
                    'credit_amount', trim_scale(l.credit_amount)::text,
                    'currency', l.currency,
                    'amount_in_currency', trim_scale(l.amount_in_currency)::text,
                    'exchange_rate', trim_scale(l.exchange_rate)::text,
                    'line_description', l.line_description,
                    'tax_code', l.tax_code,
                    'dimensions', l.dimensions,
                    'sort_order', l.sort_order)
                  ORDER BY l.sort_order, l.account_number)
             FROM journal_entry_lines l
            WHERE l.journal_entry_id = je.id
         ), '[]'::jsonb) AS lines
    FROM journal_entries je
   WHERE je.company_id = :c AND je.source_id = CAST(:s AS uuid)
   ORDER BY je.voucher_series, je.voucher_number, je.created_at
"""


async def dump_entries(session: AsyncSession, company_id: UUID, source_id: str) -> list[dict[str, Any]]:
  """Every verifikat the company holds that names `source_id`, normalised: no ids, no timestamps."""
  return [dict(row) for row in (await session.execute(text(DUMP_SQL), {"c": company_id, "s": source_id})).mappings().all()]


async def seed_mapping_rule(session: AsyncSession, company_id: UUID, user_id: UUID) -> None:
  await session.execute(
    text("""
      INSERT INTO mapping_rules
        (company_id, user_id, rule_name, rule_type, priority, merchant_pattern, debit_account, credit_account,
         vat_treatment, risk_level, default_private, requires_review, confidence_score, is_active)
      VALUES (:c, :u, 'Telia', 'merchant_name', 10, 'telia', '6212', '1930',
              'standard_25', 'LOW', false, false, 0.95, true)
    """),
    {"c": company_id, "u": user_id},
  )


@dataclass
class FlowRun:
  company_id: UUID
  dumps: list[dict[str, Any]]
  source_ids: list[str]


async def run_flows(session: AsyncSession, flows: list[Flow] = FLOWS) -> FlowRun:
  seeded = await seed_company(session)
  company_id, user_id = seeded.company_id, seeded.user_id
  await seed_mapping_rule(session, company_id, user_id)
  dumps: list[dict[str, Any]] = []
  source_ids: list[str] = []
  for flow in flows:
    if flow.input is not None:
      source_id = await insert_row(session, company_id, user_id, flow.row)
      outcome = await run_with_actor(
        USER,
        lambda flow=flow, source_id=source_id: categorize_core.categorize_transaction(
          session, user_id, company_id, source_id, flow.input or {}, on_booked="refuse", invoice_match_intercept=False
        ),
      )
      assert outcome["ok"] is True, f"{flow.name}: {outcome}"
    else:
      row = flow.row
      result = await ingest_transactions(
        session,
        company_id,
        user_id,
        [
          {
            "date": row.date,
            "description": row.description,
            "amount": row.amount,
            "currency": row.currency or "SEK",
            "external_id": f"parity-{row.date}-{row.amount:g}",
            "merchant_name": row.merchant_name,
          }
        ],
      )
      assert result["imported"] == 1, f"{flow.name}: {result}"
      source_id = str(
        await scalar(
          session,
          "SELECT id FROM transactions WHERE company_id = :c AND date = CAST(CAST(:d AS text) AS date) AND amount = :a",
          c=company_id,
          d=row.date,
          a=row.amount,
        )
      )
    source_ids.append(source_id)
    entries = await dump_entries(session, company_id, source_id)
    assert len(entries) == 1, f"{flow.name}: exactly one verifikat"
    dumps.append({"flow": flow.name, "entries": entries})
  return FlowRun(company_id, dumps, source_ids)


EVENTS_SQL = """
  SELECT e.id, e.kind, e.category, e.occurred_on::text AS occurred_on, e.subject_type, e.subject_id::text AS subject_id,
         e.currency, e.amount::text AS amount, e.amount_sek::text AS amount_sek, e.evidence, e.actor_type,
         e.mapping_version, e.jurisdiction, l.role, je.status AS entry_status, je.voucher_number,
         je.source_id::text AS linked_source_id
    FROM business_events e
    LEFT JOIN business_event_entries l ON l.business_event_id = e.id
    LEFT JOIN journal_entries je ON je.id = l.journal_entry_id
   WHERE e.company_id = :c
   ORDER BY e.created_at
"""


async def events_of(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """Every event of the company with its link and the verifikat it points at."""
  return [dict(row) for row in (await session.execute(text(EVENTS_SQL), {"c": company_id})).mappings().all()]


async def last_voucher_number(session: AsyncSession, company_id: UUID) -> int:
  return await scalar(session, "SELECT coalesce(max(last_number), 0)::int FROM voucher_sequences WHERE company_id = :c", c=company_id)


async def fail_inserts(session: AsyncSession, table: Literal["business_events", "business_event_entries"]) -> Callable[[], Any]:
  """A trigger that refuses every insert into `table`, for the failure paths."""
  fn = f"pg_test_fail_{table}"
  await session.execute(
    text(f"CREATE OR REPLACE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'pg-test: % refused', TG_TABLE_NAME; END; $$")
  )
  await session.execute(text(f"CREATE TRIGGER {fn} BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION {fn}()"))

  async def restore() -> None:
    await session.execute(text(f"DROP TRIGGER IF EXISTS {fn} ON {table}"))
    await session.execute(text(f"DROP FUNCTION IF EXISTS {fn}()"))

  return restore


@pytest.fixture
def posting_events(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], None]]:
  """vi.stubEnv('POSTING_EVENTS', mode): the environment variable the TS's postingEventsMode read."""
  yield lambda mode: monkeypatch.setenv("POSTING_EVENTS", mode)


class TestPostingParity:
  @pytest.mark.needs_stub(BANK_CONTEXT_AMOUNT)
  async def test_books_the_ingest_flow_as_main_did_with_posting_events_off(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("POSTING_EVENTS", raising=False)
    run = await run_flows(session, INGEST_FLOWS)
    names = {flow.name for flow in INGEST_FLOWS}
    # The series' first number here; the whole case books it after the eight categorize flows.
    expected = [{**dump, "entries": [{**entry, "voucher_number": 1} for entry in dump["entries"]]} for dump in fixture() if dump["flow"] in names]
    assert run.dumps == expected
    assert await events_of(session, run.company_id) == []

  async def test_books_the_categorize_flows_as_main_did_with_posting_events_off(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    booked, fixture = await self.categorize_flows(session, monkeypatch)
    assert len(fixture) == 8
    representation = fixture.pop(REPRESENTATION)
    assert {name: booked[name] for name in fixture} == fixture
    assert representation["voucher_number"] == booked[REPRESENTATION]["voucher_number"]

  @behind_pin("files", "src/lib/bookkeeping/category-mapping.ts", "representation books on 6072 at the pin")
  async def test_books_the_representation_flow_as_main_did(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    booked, fixture = await self.categorize_flows(session, monkeypatch)
    assert booked[REPRESENTATION] == fixture[REPRESENTATION]

  async def categorize_flows(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], dict[str, Any]]:
    """Each categorize flow's one verifikat, as booked here and as the TS booked it."""
    monkeypatch.delenv("POSTING_EVENTS", raising=False)
    flows = [flow for flow in FLOWS if flow.input is not None]
    names = {flow.name for flow in flows}
    run = await run_flows(session, flows)
    fixture = {dump["flow"]: dump["entries"][0] for dump in json.loads(FIXTURE.read_text()) if dump["flow"] in names}
    return {dump["flow"]: dump["entries"][0] for dump in run.dumps}, fixture

  @pytest.mark.needs_stub(f"{INGEST_AT_PIN}, {BANK_CONTEXT_AMOUNT}")
  async def test_books_the_pilot_flows_exactly_as_main_did_with_posting_events_off(self, session: AsyncSession, posting_events: Callable[[str], None]) -> None:
    posting_events("off")
    run = await run_flows(session)
    assert run.dumps == fixture()
    # Off writes nothing but the verifikat.
    assert await events_of(session, run.company_id) == []

  @pytest.mark.needs_stub(f"{INGEST_AT_PIN}, {POSTING_MODE}, {BANK_CONTEXT_AMOUNT}")
  async def test_books_the_same_verifikat_with_shadow_and_records_one_linked_event_per_posting(
    self, session: AsyncSession, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("off")
    off = await run_flows(session)
    posting_events("shadow")
    shadow = await run_flows(session)

    assert shadow.dumps == off.dumps
    assert shadow.dumps == fixture()

    events = await events_of(session, shadow.company_id)
    assert len(events) == len(FLOWS)
    for i, flow in enumerate(FLOWS):
      source_id = shadow.source_ids[i]
      event = next((e for e in events if e["subject_id"] == source_id), None)
      assert event is not None, flow.name
      assert {
        k: event[k]
        for k in ("kind", "category", "occurred_on", "subject_type", "currency", "jurisdiction", "role", "entry_status", "linked_source_id", "actor_type")
      } == {
        "kind": "bank.categorized",
        "category": flow.category,
        "occurred_on": flow.row.date,
        "subject_type": "transaction",
        "currency": flow.row.currency or "SEK",
        "jurisdiction": "SE",
        "role": "produced",
        "entry_status": "posted",
        "linked_source_id": source_id,
        "actor_type": "user" if flow.input is not None else None,
      }, flow.name
      assert float(event["amount"]) == abs(flow.row.amount), flow.name
      assert float(event["amount_sek"]) == abs(flow.row.amount_sek if flow.row.amount_sek is not None else flow.row.amount), flow.name
      assert event["voucher_number"] == shadow.dumps[i]["entries"][0]["voucher_number"], flow.name
      assert (event["mapping_version"] or "").startswith(f"{flow.mapping_source}@"), f"{flow.name}: {event['mapping_version']}"
      assert event["evidence"]["direction"] == ("out" if flow.row.amount < 0 else "in"), flow.name
      assert event["evidence"]["link_basis"] == ("user_created" if flow.input is not None else "system_derived"), flow.name

  @pytest.mark.needs_stub(f"{POSTING_MODE}, {BANK_CONTEXT_AMOUNT}")
  async def test_shadow_posts_through_a_failed_event_or_link_write_and_strict_stops_before_a_voucher_number_is_drawn(
    self, session: AsyncSession, posting_events: Callable[[str], None]
  ) -> None:
    seeded = await seed_company(session)
    company_id, user_id = seeded.company_id, seeded.user_id

    async def book(row: Row) -> dict[str, Any]:
      tx_id = await insert_row(session, company_id, user_id, row)
      outcome = await run_with_actor(
        USER,
        lambda: categorize_core.categorize_transaction(
          session, user_id, company_id, tx_id, {"is_business": True, "category": "expense_office"}, on_booked="refuse", invoice_match_intercept=False
        ),
      )
      entries = [
        dict(r)
        for r in (
          await session.execute(
            text("SELECT status, voucher_number FROM journal_entries WHERE company_id = :c AND source_id = CAST(:s AS uuid)"), {"c": company_id, "s": tx_id}
          )
        )
        .mappings()
        .all()
      ]
      booked = await scalar(session, "SELECT journal_entry_id FROM transactions WHERE id = CAST(:id AS uuid)", id=tx_id)
      return {"tx_id": tx_id, "outcome": outcome, "entries": entries, "booked": booked is not None}

    for n, table in enumerate(("business_events", "business_event_entries")):
      restore = await fail_inserts(session, table)
      try:
        # Shadow: the posting goes ahead without its event (or its link).
        posting_events("shadow")
        before = await last_voucher_number(session, company_id)
        # Distinct dates and amounts: the duplicate guard would refuse a twin.
        shadow = await book(Row(f"2026-07-1{n}", f"Kontorsmaterial {table}", -(201 + n)))
        assert shadow["outcome"]["ok"] is True, f"{table}: {shadow['outcome']}"
        assert shadow["booked"] is True
        assert shadow["entries"] == [{"status": "posted", "voucher_number": before + 1}]
        links = await session.execute(
          text("""
            SELECT 1 FROM business_event_entries l JOIN journal_entries je ON je.id = l.journal_entry_id
             WHERE je.source_id = CAST(:s AS uuid)
          """),
          {"s": shadow["tx_id"]},
        )
        assert links.all() == []

        # Strict: refused before a voucher number is drawn.
        posting_events("strict")
        drawn = await last_voucher_number(session, company_id)
        strict = await book(Row(f"2026-07-2{n}", f"Kontorsmaterial strict {table}", -(301 + n)))
        assert strict["outcome"]["ok"] is False
        assert strict["outcome"]["code"] == "TX_CATEGORIZE_JOURNAL_ENTRY_FAILED"
        assert strict["booked"] is False
        assert await last_voucher_number(session, company_id) == drawn
        # A failed event write stops before any draft; a failed link leaves the numberless draft cancelled, as any
        # failure before the commit.
        assert strict["entries"] == ([] if table == "business_events" else [{"status": "cancelled", "voucher_number": 0}])
      finally:
        await restore()

    # With nothing refused, strict posts with its event, the next number in the series: the refusals above left no gap.
    posting_events("strict")
    before = await last_voucher_number(session, company_id)
    ok = await book(Row("2026-07-03", "Kontorsmaterial", -100))
    assert ok["outcome"]["ok"] is True
    assert ok["entries"] == [{"status": "posted", "voucher_number": before + 1}]
    events = [e for e in await events_of(session, company_id) if e["subject_id"] == ok["tx_id"]]
    assert [{k: e[k] for k in ("kind", "category", "role", "entry_status")} for e in events] == [
      {"kind": "bank.categorized", "category": "expense.office", "role": "produced", "entry_status": "posted"}
    ]
    assert await detect_voucher_gaps(session, company_id, seeded.fiscal_period_id, "A") == []
