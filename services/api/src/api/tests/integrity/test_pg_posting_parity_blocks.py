"""Port of tests/pg/posting-parity-blocks.pg.test.ts: the posting port, step 2. Booking output does not change when the
expense and mileage block and the kassa and webbshop block move onto the port.

Each producer is driven through its real door on a freshly seeded company: register_expense_claim and
delete_expense_claim (utlägg and their storno), book_mileage_period (milersättning, also inside a staged operation's
approval), book_pos_sales_day (a kassa day) and the webbshop booking flow the order routes run (assert_order_bookable,
resolve_order_fx, the prefill lines, book_order_through_engine). Every verifikat a flow posts is dumped normalised and
compared with the committed fixture (tests/fixtures/posting-parity-blocks.fixture.json), taken before these producers
went through the port.

The TS's PostgREST shim and its grammar assertion have no counterpart: the doors run on the test's session. The
underlag PDFs the kassa and webbshop doors archive after the commit are not part of the verifikat; the stubbed doors'
owners mock their storage as the TS did.

What runs now: the expense and mileage doors are ported at the previous pin (purchasing.delta.08/09 bring them to this
one), so the off-mode cases run for those nine flows as split halves: their dumps equal the fixture's first nine flows,
and no business event is written. The exception is the reverse-charge claim: the door at the previous pin has no
reverse_charge input and books two lines where the fixture has six (fiktiv moms 2645/2614 and 4535/4598), so its dump
is left out of the half and compared by the whole case, which waits for purchasing.delta.08. The whole flow list also
waits for the kassa and webbshop doors (webshops.api.05/06) and the staged flow's operation scope (agent.api.24);
shadow and strict wait for the posting port's mode (bookkeeping.api.18) and the doors posting through the port. In the
halves the staged mileage flow books without its operation scope: with POSTING_EVENTS off the scope reaches nothing but
the event, so the verifikat is the same.

Amounts are dumped through trim_scale: the engine stores js_round2's Decimal, whose from_double keeps an integral
double's '.0' ('400.0' where Accounted stores '400', FOLLOWUPS); the value is the same.
"""

import json
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
from api.agent import commit_scope
from api.bookkeeping import engine
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.journal_rpc import detect_voucher_gaps
from api.expenses.claims_service import Failure, delete_expense_claim, register_expense_claim
from api.expenses.mileage_service import book_mileage_period
from api.tests.fixtures.pg import scalar, seed_company
from api.webshop_orders import book_order, booking_lines, pos_book_day
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-blocks.fixture.json"
USER = CommitActor(type="user")

POS_DOORS = "api.webshop_orders.pos_book_day.book_pos_sales_day"
WEBSHOP_DOORS = ", ".join(
  (
    "api.webshop_orders.book_order.assert_order_bookable",
    "api.webshop_orders.book_order.resolve_order_fx",
    "api.webshop_orders.book_order.book_order_through_engine",
    "api.webshop_orders.booking_lines.build_order_booking_lines",
    "api.webshop_orders.booking_lines.order_booking_description",
  )
)
COMMIT_SCOPE = "api.agent.commit_scope.run_in_operation_commit"
POSTING_MODE = "api.bookkeeping.posting_mode.posting_events_mode"
# purchasing.delta.08 and .09 bring the expense and mileage doors to the pin: the reverse_charge input, and posting through
# the port with its business events.
EXPENSES_AT_PIN = "files:src/lib/expenses/expense-claims-service.ts"
MILEAGE_AT_PIN = "files:src/lib/mileage/mileage-service.ts"
ALL_DOORS = f"{POS_DOORS}, {WEBSHOP_DOORS}, {COMMIT_SCOPE}, {EXPENSES_AT_PIN}"


@dataclass
class Seed:
  session: AsyncSession
  user_id: UUID
  company_id: UUID
  employee_id: UUID
  # False in the split halves: the staged flow books without its operation scope (see the module docstring).
  scoped: bool = True


@dataclass
class Posted:
  """What a flow posted, in posting order, and the record it posted for."""

  entry_ids: list[str]
  subject_id: str | None


@dataclass
class ExpectedEvent:
  """The business event shadow mode records for one posting of a flow."""

  kind: str
  role: Literal["produced", "reversal"]
  category: str | None
  subject_type: str | None
  mapping_source: str | None
  party_type: Any = ...
  currency: Any = ...
  direction: Literal["in", "out"] | None = None
  link_basis: str | None = None

  def but(self, **changes: Any) -> "ExpectedEvent":
    return ExpectedEvent(**{**self.__dict__, **changes})


@dataclass
class Flow:
  name: str
  run: Callable[[Seed], Awaitable[Posted]]
  events: list[ExpectedEvent] = field(default_factory=list)


CLAIM = ExpectedEvent("expense.claimed", "produced", None, "expense_claim", "se.expense-claim")
MILEAGE = ExpectedEvent("expense.mileage_allowance", "produced", "expense.personnel", None, "se.mileage-allowance", currency="SEK")
KASSA = ExpectedEvent("sale.pos_daily_takings", "produced", "income.sales", None, "se.pos-daily-takings", direction="in")
WEBBSHOP = ExpectedEvent("sale.webshop_order", "produced", "income.sales", None, "se.webshop-order-lines")


async def insert_employee(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  employee_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO employees (id, company_id, user_id, first_name, last_name, personnummer, personnummer_last4, employment_start)
      VALUES (:id, :c, :u, 'Sofie', 'Persson', :pnr, '0000', '2026-01-01')
    """),
    {"id": employee_id, "c": company_id, "u": user_id, "pnr": f"enc-{employee_id}"},
  )
  return employee_id


async def insert_trip(seed: Seed, *, date: str, km: float, vehicle: str = "own_car", registration: str | None = None, employee_id: UUID | None = None) -> str:
  trip_id = await scalar(
    seed.session,
    """
    INSERT INTO mileage_trips
      (company_id, user_id, employee_id, trip_date, vehicle_type, vehicle_registration, distance_km,
       from_location, to_location, purpose, status)
    VALUES (:c, :u, :e, CAST(CAST(:d AS text) AS date), :v, :r, :km, 'Kontoret', 'Kunden', 'Kundbesök', 'draft')
    RETURNING id
    """,
    c=seed.company_id,
    u=seed.user_id,
    e=employee_id,
    d=date,
    v=vehicle,
    r=registration,
    km=km,
  )
  return str(trip_id)


def pos_day(**overrides: Any) -> dict[str, Any]:
  return {
    "businessDate": "2026-09-30",
    "currency": "SEK",
    "sales": {"net": 100, "vat": 12, "gross": 112},
    "vatGroups": [{"ratePercent": 12, "net": 100, "vat": 12, "gross": 112}],
    "tenders": [{"kind": "card", "method": "card", "amount": 112, "tips": 0, "receiptCount": 1}],
    "tips": 0,
    "discounts": 0,
    "refunds": {"count": 0, "gross": 0},
    "receiptCount": 1,
    "firstReceiptNumber": "1001",
    "lastReceiptNumber": "1001",
    "firstPaidAt": None,
    "lastPaidAt": None,
    "categories": [],
    "receipts": [],
    "issues": [],
    **overrides,
  }


async def insert_pos_day(seed: Seed, day: dict[str, Any]) -> tuple[str, str]:
  connection_id = await scalar(
    seed.session,
    """
    INSERT INTO pos_connections
      (company_id, provider, provider_name, venue_ref, venue_name, connection_handle, status, sync_from)
    VALUES (:c, 'heynow', 'Heynow', :venue, 'Restaurang Test', :handle, 'active', '2026-09-01')
    RETURNING id
    """,
    c=seed.company_id,
    venue=str(uuid4())[:16],
    handle=f"pos_{uuid4().hex}",
  )
  sha = "b" * 64
  day_id = await scalar(
    seed.session,
    """
    INSERT INTO pos_sales_days
      (company_id, connection_id, business_date, status, gross, net, vat, tips, receipt_count, day,
       raw_body, raw_content_type, raw_sha256, fetched_at)
    VALUES (:c, :conn, CAST(CAST(:d AS text) AS date), 'ready', :gross, :net, :vat, :tips, :receipts, CAST(:day AS jsonb),
            '{"receipts":[]}', 'application/json', :sha, now())
    RETURNING id
    """,
    c=seed.company_id,
    conn=connection_id,
    d=day["businessDate"],
    gross=day["sales"]["gross"],
    net=day["sales"]["net"],
    vat=day["sales"]["vat"],
    tips=day["tips"],
    receipts=day["receiptCount"],
    day=json.dumps(day),
    sha=sha,
  )
  return str(day_id), sha


async def insert_order(
  seed: Seed,
  *,
  order_number: str,
  order_date: str,
  paid_date: str | None,
  total: float,
  total_tax: float,
  total_sek: float | None,
  exchange_rate: float | None,
  vat_breakdown: list[dict[str, Any]],
  row_type: Literal["order", "refund"] = "order",
  currency: str = "SEK",
  payment_method: str = "swish",
) -> str:
  order_id = await scalar(
    seed.session,
    """
    INSERT INTO webshop_orders
      (company_id, user_id, platform, store_scope, row_type, parent_order_id, external_id,
       platform_order_id, order_number, status, is_paid, order_date, paid_date,
       currency, total, total_tax, total_sek, exchange_rate, vat_breakdown,
       payment_method, payment_method_title)
    VALUES (:c, :u, 'woocommerce', 'butik.example.se', :row_type, NULL, :external_id,
            :order_number, :order_number, 'processing', true, CAST(CAST(:order_date AS text) AS date), CAST(CAST(:paid_date AS text) AS date),
            :currency, :total, :total_tax, :total_sek, :rate, CAST(:vat AS jsonb), :method, :method)
    RETURNING id
    """,
    c=seed.company_id,
    u=seed.user_id,
    row_type=row_type,
    external_id=f"woo_butik.example.se_{row_type}_{order_number}_{uuid4()}",
    order_number=order_number,
    order_date=order_date,
    paid_date=paid_date,
    currency=currency,
    total=total,
    total_tax=total_tax,
    total_sek=total_sek,
    rate=exchange_rate,
    vat=json.dumps(vat_breakdown),
    method=payment_method,
  )
  return str(order_id)


async def register(seed: Seed, input_: dict[str, Any]) -> Posted:
  result = await register_expense_claim(seed.session, seed.company_id, seed.user_id, input_)
  assert not isinstance(result, Failure), result
  return Posted([str(result["journal_entry_id"])], str(result["id"]))


async def book_mileage(seed: Seed, **params: Any) -> Posted:
  params.setdefault("counter_account", "2820")
  result = await book_mileage_period(seed.session, seed.company_id, seed.user_id, **params)
  assert result.ok, result
  assert result.journal_entry_id is not None
  return Posted([result.journal_entry_id], None)


async def book_day(seed: Seed, day: dict[str, Any]) -> Posted:
  day_id, sha = await insert_pos_day(seed, day)
  outcome = await pos_book_day.book_pos_sales_day(seed.session, seed.company_id, seed.user_id, {"day_id": day_id, "expected_raw_sha256": sha})
  assert outcome["ok"] and not outcome.get("dryRun"), outcome
  return Posted([str(outcome["data"]["journal_entry_id"])], day_id)


async def book_webshop_order(seed: Seed, order_id: str) -> Posted:
  """The webbshop door as both order routes run it, per order."""
  order = (
    (await seed.session.execute(text("SELECT * FROM webshop_orders WHERE id = :id AND company_id = :c"), {"id": order_id, "c": seed.company_id}))
    .mappings()
    .one()
  )
  order = dict(order)
  assert await book_order.assert_order_bookable(seed.session, seed.company_id, order) is None
  resolved = await book_order.resolve_order_fx(seed.session, seed.company_id, order)
  assert resolved is not None
  entry_date = str(resolved.get("paid_date") or resolved["order_date"])
  fiscal_period_id = await engine.find_fiscal_period(seed.session, seed.company_id, entry_date)
  assert fiscal_period_id is not None
  outcome = await book_order.book_order_through_engine(
    seed.session,
    seed.company_id,
    seed.user_id,
    resolved,
    {
      "fiscal_period_id": fiscal_period_id,
      "entry_date": entry_date,
      "description": booking_lines.order_booking_description(resolved),
      "lines": booking_lines.build_order_booking_lines(order=resolved),
    },
  )
  assert outcome["ok"], outcome
  return Posted([str(outcome["journal_entry_id"])], order_id)


async def _claim_then_remove(seed: Seed) -> Posted:
  posted = await register(
    seed,
    {
      "description": "Felregistrerat utlägg",
      "expense_date": "2026-03-09",
      "amount": 300,
      "vat_amount": 60,
      "currency": "SEK",
      "expense_account": "5460",
      "claimant_name": "Joakim Hansson",
    },
  )
  assert posted.subject_id is not None
  removed = await delete_expense_claim(seed.session, seed.company_id, seed.user_id, posted.subject_id)
  assert not isinstance(removed, Failure), removed
  return Posted([*posted.entry_ids, str(removed["reversal_entry_id"])], posted.subject_id)


async def _owner_trips(seed: Seed) -> Posted:
  await insert_trip(seed, date="2026-04-07", km=100)
  await insert_trip(seed, date="2026-04-14", km=42.5)
  return await book_mileage(seed, from_="2026-04-01", to="2026-04-30", entry_date="2026-04-30")


async def _employee_trips(seed: Seed) -> Posted:
  await insert_trip(seed, date="2026-05-05", km=120, employee_id=seed.employee_id)
  await insert_trip(seed, date="2026-05-06", km=60, vehicle="company_car_electric", registration="ABC123", employee_id=seed.employee_id)
  return await book_mileage(seed, from_="2026-05-01", to="2026-05-31", entry_date="2026-05-31", employee_id=str(seed.employee_id), counter_account="2820")


async def _staged_trips(seed: Seed) -> Posted:
  trip_id = await insert_trip(seed, date="2026-06-10", km=18)

  def book() -> Awaitable[Posted]:
    return book_mileage(
      seed, from_="2026-06-01", to="2026-06-30", entry_date="2026-06-30", counter_account="1930", created_via="mcp", expected_trip_ids=[trip_id]
    )

  if not seed.scoped:
    return await book()
  return await commit_scope.run_in_operation_commit(str(uuid4()), book)


async def _webshop(seed: Seed, **order: Any) -> Posted:
  return await book_webshop_order(seed, await insert_order(seed, **order))


FLOWS: list[Flow] = [
  Flow(
    "expenses: owner claim in SEK with ingående moms",
    lambda seed: register(
      seed,
      {
        "description": "USB-hubb",
        "expense_date": "2026-03-02",
        "amount": 500,
        "vat_amount": 100,
        "currency": "SEK",
        "expense_account": "5410",
        "claimant_name": "Joakim Hansson",
      },
    ),
    [CLAIM.but(party_type=None, currency="SEK", link_basis="user_created")],
  ),
  Flow(
    "expenses: employee claim with a project tag",
    lambda seed: register(
      seed,
      {
        "description": "Tågbiljett",
        "expense_date": "2026-03-03",
        "amount": 265,
        "vat_amount": 15,
        "currency": "SEK",
        "expense_account": "5810",
        "employee_id": str(seed.employee_id),
        "dimensions": {"6": "P100"},
      },
    ),
    [CLAIM.but(party_type="employee")],
  ),
  Flow(
    "expenses: claim in euro at an explicit rate",
    lambda seed: register(
      seed,
      {
        "description": "Konferensavgift",
        "expense_date": "2026-03-04",
        "amount": 100,
        "vat_amount": 0,
        "currency": "EUR",
        "exchange_rate": 11.25,
        "expense_account": "6990",
        "claimant_name": "Joakim Hansson",
      },
    ),
    [CLAIM.but(currency="EUR")],
  ),
  Flow(
    "expenses: service bought abroad under reverse charge",
    lambda seed: register(
      seed,
      {
        "description": "Molntjänst",
        "expense_date": "2026-03-05",
        "amount": 800,
        "vat_amount": 0,
        "currency": "SEK",
        "expense_account": "6540",
        "claimant_name": "Joakim Hansson",
        "reverse_charge": "eu_services",
      },
    ),
    [CLAIM],
  ),
  Flow(
    "expenses: custom lines from the advanced booking step",
    lambda seed: register(
      seed,
      {
        "description": "Lunch med kund",
        "expense_date": "2026-03-06",
        "amount": 560,
        "vat_amount": 0,
        "currency": "SEK",
        "expense_account": "6071",
        "claimant_name": "Joakim Hansson",
        "lines": [
          {"account_number": "6071", "debit_amount": 500, "credit_amount": 0, "line_description": "Representation"},
          {"account_number": "2641", "debit_amount": 60, "credit_amount": 0, "line_description": "Moms"},
          {"account_number": "2893", "debit_amount": 0, "credit_amount": 560},
        ],
      },
    ),
    [CLAIM.but(mapping_source=None)],
  ),
  Flow(
    "expenses: a registered claim removed again (storno)",
    _claim_then_remove,
    [CLAIM, ExpectedEvent("ledger.storno", "reversal", None, "expense_claim", None)],
  ),
  Flow(
    "mileage: owner trips of an aktiebolag on the default counter account",
    _owner_trips,
    [MILEAGE.but(party_type=None, link_basis="user_created")],
  ),
  Flow("mileage: employee trips in two vehicle types on 2820", _employee_trips, [MILEAGE.but(party_type="employee")]),
  Flow(
    "mileage: approved from a staged operation, the trip set frozen",
    _staged_trips,
    [MILEAGE.but(link_basis="agent_proposed_user_approved")],
  ),
  Flow("kassa: card day at 12 % moms", lambda seed: book_day(seed, pos_day()), [KASSA.but(currency="SEK", link_basis="user_created")]),
  Flow(
    "kassa: mixed tenders, two rates, tips and öresutjämning",
    lambda seed: book_day(
      seed,
      pos_day(
        businessDate="2026-10-01",
        sales={"net": 900, "vat": 127.5, "gross": 1027.5},
        vatGroups=[
          {"ratePercent": 12, "net": 750, "vat": 90, "gross": 840},
          {"ratePercent": 25, "net": 150, "vat": 37.5, "gross": 187.5},
        ],
        tenders=[
          {"kind": "card", "method": "card", "amount": 900, "tips": 40, "receiptCount": 9},
          {"kind": "cash", "method": "cash", "amount": 167.75, "tips": 0, "receiptCount": 3},
        ],
        tips=40,
        receiptCount=12,
        firstReceiptNumber="2001",
        lastReceiptNumber="2012",
      ),
    ),
    [KASSA],
  ),
  Flow(
    "webbshop: paid order in SEK at 25 % moms",
    lambda seed: _webshop(
      seed,
      order_number="1001",
      order_date="2026-08-01",
      paid_date="2026-08-01",
      total=500,
      total_tax=100,
      total_sek=500,
      exchange_rate=1,
      vat_breakdown=[{"rate": 25, "net": 400, "tax": 100}],
    ),
    [WEBBSHOP.but(currency="SEK", direction="in")],
  ),
  Flow(
    "webbshop: refund row of an order",
    lambda seed: _webshop(
      seed,
      row_type="refund",
      order_number="1001",
      order_date="2026-08-05",
      paid_date=None,
      total=-125,
      total_tax=-25,
      total_sek=-125,
      exchange_rate=1,
      vat_breakdown=[{"rate": 25, "net": 100, "tax": 25}],
    ),
    [WEBBSHOP.but(direction="out")],
  ),
  Flow(
    "webbshop: order in euro with a resolved SEK total, two rates",
    lambda seed: _webshop(
      seed,
      order_number="1003",
      order_date="2026-08-10",
      paid_date="2026-08-11",
      currency="EUR",
      total=61.2,
      total_tax=11.2,
      total_sek=688.5,
      exchange_rate=11.25,
      vat_breakdown=[{"rate": 25, "net": 40, "tax": 10}, {"rate": 12, "net": 10, "tax": 1.2}],
    ),
    [WEBBSHOP.but(currency="EUR", direction="in")],
  ),
]

# The flows whose doors are ported: the expense and mileage block, ahead of kassa and webbshop in the fixture.
PORTED_FLOWS = [flow for flow in FLOWS if flow.name.startswith(("expenses:", "mileage:"))]
assert FLOWS[: len(PORTED_FLOWS)] == PORTED_FLOWS
REVERSE_CHARGE_FLOW = "expenses: service bought abroad under reverse charge"

# A storno's line order follows the order reverse_entry reads its original's lines back in, so a storno's lines are
# compared as a set: in account and amount order, without sort_order.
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
                    'sort_order', CASE WHEN je.source_type = 'storno' THEN NULL ELSE l.sort_order END)
                  ORDER BY CASE WHEN je.source_type = 'storno' THEN NULL ELSE l.sort_order END,
                           l.account_number, l.debit_amount, l.credit_amount)
             FROM journal_entry_lines l
            WHERE l.journal_entry_id = je.id
         ), '[]'::jsonb) AS lines
    FROM journal_entries je
   WHERE je.company_id = :c AND je.id = ANY(CAST(:ids AS uuid[]))
   ORDER BY je.voucher_series, je.voucher_number, je.created_at
"""


def fixture() -> list[dict[str, Any]]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


async def dump_entries(session: AsyncSession, company_id: UUID, entry_ids: list[str]) -> list[dict[str, Any]]:
  """The verifikat a flow posted, normalised: no ids, no timestamps."""
  rows = (await session.execute(text(DUMP_SQL), {"c": company_id, "ids": entry_ids})).mappings().all()
  return [dict(row) for row in rows]


@dataclass
class FlowRun:
  company_id: UUID
  fiscal_period_id: UUID
  dumps: list[dict[str, Any]]
  posted: list[Posted]


async def run_flows(session: AsyncSession, flows: list[Flow] = FLOWS, *, scoped: bool = True) -> FlowRun:
  seeded = await seed_company(session)
  seed = Seed(session, seeded.user_id, seeded.company_id, await insert_employee(session, seeded.company_id, seeded.user_id), scoped)
  dumps: list[dict[str, Any]] = []
  posted: list[Posted] = []
  for flow in flows:
    result = await run_with_actor(USER, lambda flow=flow: flow.run(seed))
    entries = await dump_entries(session, seeded.company_id, result.entry_ids)
    assert len(entries) == len(result.entry_ids), f"{flow.name}: one verifikat per posting"
    posted.append(result)
    dumps.append({"flow": flow.name, "entries": entries})
  return FlowRun(seeded.company_id, seeded.fiscal_period_id, dumps, posted)


EVENTS_SQL = """
  SELECT e.id, e.kind, e.category, e.occurred_on::text AS occurred_on, e.subject_type, e.subject_id::text AS subject_id,
         e.party_type, e.party_id::text AS party_id, e.currency, e.amount::text AS amount, e.amount_sek::text AS amount_sek,
         e.evidence, e.pending_operation_id::text AS pending_operation_id, e.actor_type, e.mapping_version, e.jurisdiction,
         l.role, l.journal_entry_id::text AS journal_entry_id, je.status AS entry_status
    FROM business_events e
    LEFT JOIN business_event_entries l ON l.business_event_id = e.id
    LEFT JOIN journal_entries je ON je.id = l.journal_entry_id
   WHERE e.company_id = :c
   ORDER BY e.created_at
"""


async def events_of(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """Every event of the company with its links and the verifikat each points at."""
  return [dict(row) for row in (await session.execute(text(EVENTS_SQL), {"c": company_id})).mappings().all()]


async def link_counts(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """The company's live verifikat (draft-free) with how many event links each has."""
  rows = await session.execute(
    text("""
      SELECT je.id, je.source_type,
             (SELECT count(*)::int FROM business_event_entries l WHERE l.journal_entry_id = je.id) AS links
        FROM journal_entries je
       WHERE je.company_id = :c AND je.status IN ('posted', 'reversed')
       ORDER BY je.voucher_series, je.voucher_number
    """),
    {"c": company_id},
  )
  return [dict(row) for row in rows.mappings().all()]


async def last_voucher_number(session: AsyncSession, company_id: UUID) -> int:
  return await scalar(session, "SELECT coalesce(max(last_number), 0)::int FROM voucher_sequences WHERE company_id = :c", c=company_id)


async def fail_inserts(session: AsyncSession, table: Literal["business_events", "business_event_entries"]) -> Callable[[], Awaitable[None]]:
  """A trigger that refuses every insert into `table`, for the failure paths."""
  fn = f"pg_test_blocks_fail_{table}"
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


class TestPostingParityBlocks:
  async def test_books_the_ported_flows_exactly_as_before_the_move_with_posting_events_off(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.delenv("POSTING_EVENTS", raising=False)
    run = await run_flows(session, PORTED_FLOWS, scoped=False)
    expected = fixture()[: len(PORTED_FLOWS)]
    assert [dump for dump in run.dumps if dump["flow"] != REVERSE_CHARGE_FLOW] == [dump for dump in expected if dump["flow"] != REVERSE_CHARGE_FLOW]

  async def test_off_writes_no_business_event_for_the_ported_flows(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("POSTING_EVENTS", raising=False)
    run = await run_flows(session, PORTED_FLOWS, scoped=False)
    assert await events_of(session, run.company_id) == []
    assert [entry for entry in await link_counts(session, run.company_id) if entry["links"] > 0] == []

  @pytest.mark.needs_stub(ALL_DOORS)
  async def test_books_the_flows_exactly_as_before_the_move_with_posting_events_off(self, session: AsyncSession, posting_events: Callable[[str], None]) -> None:
    posting_events("off")
    run = await run_flows(session)
    assert run.dumps == fixture()

  @pytest.mark.needs_stub(ALL_DOORS)
  async def test_off_writes_no_business_event(self, session: AsyncSession, posting_events: Callable[[str], None]) -> None:
    posting_events("off")
    run = await run_flows(session)
    assert await events_of(session, run.company_id) == []
    assert [entry for entry in await link_counts(session, run.company_id) if entry["links"] > 0] == []

  @pytest.mark.needs_stub(f"{ALL_DOORS}, {MILEAGE_AT_PIN}, {POSTING_MODE}")
  async def test_books_the_same_verifikat_with_shadow_and_links_exactly_one_event_to_every_posting(
    self, session: AsyncSession, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("off")
    off = await run_flows(session)
    posting_events("shadow")
    shadow = await run_flows(session)

    assert shadow.dumps == off.dumps
    assert shadow.dumps == fixture()

    # Every verifikat the moved producers posted has its event: exactly one link each.
    counts = await link_counts(session, shadow.company_id)
    assert len(counts) == sum(len(flow.events) for flow in FLOWS)
    assert [entry for entry in counts if entry["links"] != 1] == []

    events = await events_of(session, shadow.company_id)
    assert len(events) == len(counts)
    employee_id = await scalar(session, "SELECT id::text FROM employees WHERE company_id = :c", c=shadow.company_id)
    for flow, posted in zip(FLOWS, shadow.posted, strict=True):
      assert len(posted.entry_ids) == len(flow.events), flow.name
      for j, (entry_id, expected) in enumerate(zip(posted.entry_ids, flow.events, strict=True)):
        linked = [event for event in events if event["journal_entry_id"] == entry_id]
        assert len(linked) == 1, f"{flow.name} #{j}"
        event = linked[0]
        assert event["kind"] == expected.kind, flow.name
        assert event["role"] == expected.role, flow.name
        assert event["category"] == expected.category, flow.name
        assert event["subject_type"] == expected.subject_type, flow.name
        assert event["subject_id"] == (posted.subject_id if expected.subject_type else None), flow.name
        assert event["jurisdiction"] == "SE", flow.name
        assert event["actor_type"] == "user", flow.name
        if expected.party_type is not ...:
          assert event["party_type"] == expected.party_type, flow.name
        if expected.currency is not ...:
          assert event["currency"] == expected.currency, flow.name
        if expected.party_type == "employee":
          assert event["party_id"] == employee_id, flow.name
        if expected.direction:
          assert event["evidence"]["direction"] == expected.direction, flow.name
        if expected.link_basis:
          assert event["evidence"]["link_basis"] == expected.link_basis, flow.name
        if expected.mapping_source is None:
          assert event["mapping_version"] is None, flow.name
        else:
          assert (event["mapping_version"] or "").startswith(f"{expected.mapping_source}@"), f"{flow.name}: {event['mapping_version']}"
        assert len(event["occurred_on"]) == 10 and event["occurred_on"][4] == "-" and event["occurred_on"][7] == "-", flow.name
        if expected.role == "produced":
          # The magnitude of the business act, never negative.
          assert float(event["amount"]) > 0, flow.name

    # Inside the staged operation's approval the event names the operation.
    staged_index = next(i for i, flow in enumerate(FLOWS) if flow.name.startswith("mileage: approved"))
    staged = next(event for event in events if event["journal_entry_id"] == shadow.posted[staged_index].entry_ids[0])
    assert staged["pending_operation_id"] is not None and len(staged["pending_operation_id"]) == 36
    assert staged["evidence"]["link_evidence"] == {"pending_operation_id": staged["pending_operation_id"]}

  @pytest.mark.needs_stub(f"{POS_DOORS}, {EXPENSES_AT_PIN}, {POSTING_MODE}")
  async def test_shadow_posts_through_a_failed_event_or_link_write_and_strict_stops_before_a_voucher_number_is_drawn(
    self, session: AsyncSession, posting_events: Callable[[str], None]
  ) -> None:
    seeded = await seed_company(session)
    company_id, user_id = seeded.company_id, seeded.user_id
    seed = Seed(session, user_id, company_id, await insert_employee(session, company_id, user_id))

    async def claim(n: int, label: str) -> dict[str, Any] | Failure:
      return await run_with_actor(
        USER,
        lambda: register_expense_claim(
          session,
          company_id,
          user_id,
          {
            "description": f"Kontorsmaterial {label}",
            "expense_date": f"2026-07-{n:02d}",
            "amount": 100 + n,
            "vat_amount": 20,
            "currency": "SEK",
            "expense_account": "6110",
            "claimant_name": "Joakim Hansson",
          },
        ),
      )

    async def day(n: int) -> tuple[dict[str, Any], str | None]:
      day_id, sha = await insert_pos_day(seed, pos_day(businessDate=f"2026-09-{n:02d}"))
      outcome = await run_with_actor(
        USER, lambda: pos_book_day.book_pos_sales_day(session, company_id, user_id, {"day_id": day_id, "expected_raw_sha256": sha})
      )
      linked = await scalar(session, "SELECT journal_entry_id::text FROM pos_sales_days WHERE id = :id", id=day_id)
      return outcome, linked

    async def links_of(entry_id: str) -> int:
      return await scalar(session, "SELECT count(*)::int FROM business_event_entries WHERE journal_entry_id = CAST(:je AS uuid)", je=entry_id)

    for n, table in enumerate(("business_events", "business_event_entries")):
      restore = await fail_inserts(session, table)
      try:
        # Shadow: both doors post, without their event (or its link).
        posting_events("shadow")
        before = await last_voucher_number(session, company_id)
        registered = await claim(1 + n, f"shadow {table}")
        assert not isinstance(registered, Failure), registered
        assert await links_of(str(registered["journal_entry_id"])) == 0
        shadow_outcome, shadow_entry = await day(1 + n)
        assert shadow_outcome["ok"], shadow_outcome
        assert shadow_entry is not None
        assert await links_of(shadow_entry) == 0
        assert await last_voucher_number(session, company_id) == before + 2

        # Strict: both doors refuse before a voucher number is drawn.
        posting_events("strict")
        drawn = await last_voucher_number(session, company_id)
        with pytest.raises(Exception):  # noqa: B017 - the TS asserted only that it rejects
          await claim(11 + n, f"strict {table}")
        strict_outcome, strict_entry = await day(11 + n)
        assert strict_outcome["ok"] is False
        assert strict_outcome["code"] == "POS_DAY_BOOKING_FAILED"
        assert strict_entry is None
        assert await last_voucher_number(session, company_id) == drawn
        # The refused claim's row is removed again, as for any refused booking.
        claims = await session.execute(
          text("SELECT 1 FROM expense_claims WHERE company_id = :c AND description = :d"), {"c": company_id, "d": f"Kontorsmaterial strict {table}"}
        )
        assert claims.all() == []
      finally:
        await restore()

    # With nothing refused, strict posts with the event, the next number in the series: the refusals above left no gap.
    posting_events("strict")
    before = await last_voucher_number(session, company_id)
    ok = await claim(20, "strict ok")
    assert not isinstance(ok, Failure), ok
    ok_outcome, ok_entry = await day(20)
    assert ok_outcome["ok"], ok_outcome
    assert await last_voucher_number(session, company_id) == before + 2
    assert await links_of(str(ok["journal_entry_id"])) == 1
    assert ok_entry is not None
    assert await links_of(ok_entry) == 1
    assert await detect_voucher_gaps(session, company_id, seeded.fiscal_period_id, "A") == []
