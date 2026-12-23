"""Port of tests/pg/posting-parity-tax-assets.pg.test.ts: the posting port, step 2b. Booking output does not change when
the VAT and Skatteverket block and the asset block move onto the port.

Each producer is driven through its real door on freshly seeded companies: book_vat_settlement (the momsredovisning
verifikat of a period, also inside a staged operation's approval), bokfor_skattekonto_transactions_batch (settled
skattekonto rows drafted and committed, also staged) and bokfor_skattekonto_transaction (one row drafted for review),
create_skattekonto_transfer_draft (the transfer drafted when an enskild firma moves its skattekonto to 2012),
commit_annual_postings (planenlig avskrivning through commit_asset_depreciation, also staged) and dispose_asset (a sale
with moms and a scrapping through commit_asset_disposal). Every verifikat a flow writes is dumped normalised and compared
with the committed fixture (tests/fixtures/posting-parity-tax-assets.fixture.json), taken before these producers went
through the port. With POSTING_EVENTS=shadow the dump is the same and every verifikat has exactly one event linked; a
failed event or link write still posts under shadow and stops the posting before a voucher number is drawn under strict.

The TS's PostgREST shim and its grammar assertion have no counterpart: the doors run on the test's session. Amounts are
dumped through trim_scale (numeric '1000.0' and '1000' are the same amount). Every flow books through a door that is
still a stub, so every case waits for reports.api.09 (VAT), skatteverket.api.04/07 (skattekonto), closing.api.04
(assets) and agent.api.24 (the staged approvals).
"""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
import structlog
from api.accounts.ops import LedgerOperationContext
from api.agent import commit_scope
from api.bookkeeping import engine
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.journal_rpc import detect_voucher_gaps
from api.closing import service as closing
from api.reports import vat_settlement_booking
from api.settings import settings
from api.skatteverket import service as skatteverket
from api.skatteverket import skattekonto_booking
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_fiscal_period, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

DOORS = ", ".join(
  (
    "api.reports.vat_settlement_booking.book_vat_settlement",
    "api.skatteverket.skattekonto_booking.bokfor_skattekonto_transaction",
    "api.skatteverket.skattekonto_booking.bokfor_skattekonto_transactions_batch",
    "api.skatteverket.service.create_skattekonto_transfer_draft",
    "api.closing.service.commit_annual_postings",
    "api.closing.service.dispose_asset",
    "api.agent.commit_scope.run_in_operation_commit",
  )
)

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub(DOORS)]

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-tax-assets.fixture.json"
USER = CommitActor(type="user")
type Line = tuple[str, Decimal | int, Decimal | int]
STAGED = "agent_proposed_user_approved"


@dataclass
class Seed:
  """An aktiebolag for the VAT, skattekonto and asset flows, and an enskild firma for the skattekonto account move."""

  session: AsyncSession
  user_id: UUID
  company_id: UUID
  fiscal_period_id: UUID
  firm_company_id: UUID

  @property
  def companies(self) -> list[UUID]:
    return [self.company_id, self.firm_company_id]

  def operation(self, company_id: UUID | None = None) -> LedgerOperationContext:
    return LedgerOperationContext(session=self.session, company_id=company_id or self.company_id, log=structlog.get_logger("test"), user_id=self.user_id)


@dataclass
class Posted:
  """What a flow wrote, in writing order, and the record each verifikat was written for."""

  company_id: UUID
  entry_ids: list[str]
  subject_ids: list[str | None]


@dataclass
class ExpectedEvent:
  """The business event shadow mode records for one verifikat of a flow."""

  kind: str
  category: str | None
  occurred_on: str
  # The handle type of the subject; its id is the flow's subject_ids entry.
  subject_type: str | None
  # The rule source mapping_version names.
  mapping_source: str
  amount: int
  direction: Literal["in", "out"] | None = None
  # user_created, or agent_proposed_user_approved inside a staged approval; None for none.
  link_basis: str | None = "user_created"


@dataclass
class Flow:
  """One scripted booking through a real door, with one event per verifikat in writing order."""

  name: str
  run: Callable[[Seed], Awaitable[Posted]]
  events: list[ExpectedEvent]


def vat_settled(on: str, amount: int, direction: Literal["in", "out"], link_basis: str = "user_created") -> ExpectedEvent:
  return ExpectedEvent("vat.settled", "se.tax.settlement", on, None, "se.vat-settlement", amount, direction, link_basis)


def tax_account(on: str, amount: int, direction: Literal["in", "out"], link_basis: str = "user_created") -> ExpectedEvent:
  return ExpectedEvent("se.tax_account.booked", "se.tax.settlement", on, None, "se.skattekonto-rules", amount, direction, link_basis)


def depreciated(amount: int, link_basis: str = "user_created") -> ExpectedEvent:
  return ExpectedEvent("asset.depreciated", None, "2026-12-31", "asset", "se.asset-depreciation", amount, None, link_basis)


def disposed(on: str, amount: int, direction: Literal["in", "out"] | None = None) -> ExpectedEvent:
  return ExpectedEvent("asset.disposed", None, on, "asset", "se.asset-disposal", amount, direction)


async def rows(session: AsyncSession, sql: str, **params: Any) -> list[dict[str, Any]]:
  return [dict(row) for row in (await session.execute(text(sql), params)).mappings()]


async def as_user[T](fn: Callable[[], Awaitable[T]]) -> T:
  return await run_with_actor(USER, fn)


async def in_approval[T](fn: Callable[[], Awaitable[T]]) -> T:
  return await commit_scope.run_in_operation_commit(str(uuid4()), fn)


async def post_setup_entry(seed: Seed, company_id: UUID, entry_date: str, description: str, lines: list[Line]) -> None:
  """A verifikat the flows book on top of: posted through the engine directly, never dumped."""
  period_id = await scalar(
    seed.session,
    "SELECT id FROM fiscal_periods WHERE company_id = :c AND period_start <= :d AND period_end >= :d",
    c=company_id,
    d=date.fromisoformat(entry_date),
  )
  await engine.create_journal_entry(
    seed.session,
    company_id,
    seed.user_id,
    {
      "fiscal_period_id": str(period_id),
      "entry_date": entry_date,
      "description": description,
      "source_type": "manual",
      "lines": [{"account_number": account, "debit_amount": debit, "credit_amount": credit} for account, debit, credit in lines],
    },
  )


async def settle_vat(seed: Seed, period: int) -> Posted:
  outcome = await vat_settlement_booking.book_vat_settlement(seed.operation(), {"period_type": "quarterly", "year": 2026, "period": period})
  assert outcome.ok, outcome
  assert not outcome.dry_run
  return Posted(seed.company_id, [outcome.data["journal_entry_id"]], [None])


async def insert_skattekonto_row(seed: Seed, *, day: str, label: str, amount: int, identity: int | None = None) -> str:
  """A settled Skatteverket event as the sync writes it."""
  row_id = str(uuid4())
  await seed.session.execute(
    text("""
      INSERT INTO skattekonto_transactions
        (id, company_id, dedup_key, transaktionsdatum, transaktionstext, belopp_skatteverket, status, transaktionsidentitet)
      VALUES (CAST(:id AS uuid), :c, :dedup_key, :day, :label, :amount, 'booked', :identity)
    """),
    {
      "id": row_id,
      "c": seed.company_id,
      "dedup_key": f"pg-real-{row_id}",
      "day": date.fromisoformat(day),
      "label": label,
      "amount": amount,
      "identity": identity,
    },
  )
  return row_id


async def book_skattekonto_rows(seed: Seed, ids: list[str]) -> Posted:
  result = await skattekonto_booking.bokfor_skattekonto_transactions_batch(seed.session, seed.company_id, seed.user_id, ids)
  assert (result["summary"]["total"], result["summary"]["succeeded"]) == (len(ids), len(ids)), result["results"]
  return Posted(seed.company_id, [row["journal_entry_id"] for row in result["results"]], [None] * len(ids))


async def insert_asset(seed: Seed, *, name: str, acquired: str, cost: int, life_months: int) -> str:
  asset_id = str(uuid4())
  await seed.session.execute(
    text("""
      INSERT INTO assets (id, user_id, company_id, name, category, acquisition_date, acquisition_cost, salvage_value,
                          useful_life_months, depreciation_method, bas_asset_account, bas_accumulated_account, bas_expense_account)
      VALUES (CAST(:id AS uuid), :u, :c, :name, 'equipment', :acquired, :cost, 0, :life, 'linear', '1220', '1229', '7832')
    """),
    {
      "id": asset_id,
      "u": seed.user_id,
      "c": seed.company_id,
      "name": name,
      "acquired": date.fromisoformat(acquired),
      "cost": cost,
      "life": life_months,
    },
  )
  return asset_id


async def commit_depreciation(seed: Seed, asset_ids: list[str]) -> dict[str, Any]:
  return await closing.commit_annual_postings(seed.session, seed.company_id, seed.user_id, str(seed.fiscal_period_id), asset_ids=asset_ids)


async def depreciate(seed: Seed, asset_ids: list[str]) -> Posted:
  result = await commit_depreciation(seed, asset_ids)
  assert result["skipped"] == []
  assert [str(p["assetId"]) for p in result["posted"]] == asset_ids
  return Posted(seed.company_id, [str(p["entry"]["id"]) for p in result["posted"]], list(asset_ids))


async def dispose(seed: Seed, asset_id: str, body: dict[str, Any]) -> Posted:
  result = await closing.dispose_asset(seed.session, seed.company_id, seed.user_id, asset_id, {**body, "fiscal_period_id": str(seed.fiscal_period_id)})
  assert result["disposal_entry"] is not None
  return Posted(seed.company_id, [str(result["disposal_entry"]["id"])], [asset_id])


async def vat_to_pay(seed: Seed) -> Posted:
  await post_setup_entry(seed, seed.company_id, "2026-02-10", "Försäljning", [("1930", 12500, 0), ("3001", 0, 10000), ("2611", 0, 2500)])
  await post_setup_entry(seed, seed.company_id, "2026-02-20", "Kontorsmaterial", [("6110", 2000, 0), ("2641", 500, 0), ("1930", 0, 2500)])
  return await settle_vat(seed, 1)


async def vat_to_reclaim_staged(seed: Seed) -> Posted:
  await post_setup_entry(seed, seed.company_id, "2026-05-05", "Maskininköp", [("5410", 20000, 0), ("2641", 5000, 0), ("1930", 0, 25000)])
  await post_setup_entry(
    seed, seed.company_id, "2026-05-10", "Försäljning", [("1930", Decimal("1250.5"), 0), ("3001", 0, Decimal("1000.4")), ("2611", 0, Decimal("250.1"))]
  )
  return await in_approval(lambda: settle_vat(seed, 2))


async def skattekonto_batch(seed: Seed) -> Posted:
  return await book_skattekonto_rows(
    seed,
    [
      await insert_skattekonto_row(seed, day="2026-07-12", label="Debiterad preliminärskatt", amount=-1000, identity=9001),
      await insert_skattekonto_row(seed, day="2026-07-14", label="Inbetalning bokförd", amount=1000, identity=9002),
      await insert_skattekonto_row(seed, day="2026-07-31", label="Kostnadsränta", amount=-12, identity=9003),
    ],
  )


async def skattekonto_draft(seed: Seed) -> Posted:
  row_id = await insert_skattekonto_row(seed, day="2026-08-12", label="Debiterad preliminärskatt", amount=-1500)
  entry = await skattekonto_booking.bokfor_skattekonto_transaction(seed.session, seed.company_id, seed.user_id, row_id)
  return Posted(seed.company_id, [str(entry["id"])], [None])


async def skattekonto_staged(seed: Seed) -> Posted:
  row_id = await insert_skattekonto_row(seed, day="2026-08-20", label="Intäktsränta", amount=3, identity=9005)
  return await in_approval(lambda: book_skattekonto_rows(seed, [row_id]))


async def skattekonto_account_transfer(seed: Seed) -> Posted:
  await post_setup_entry(seed, seed.firm_company_id, "2026-03-12", "Inbetalning till skattekontot", [("1630", 800, 0), ("1930", 0, 800)])
  await seed.session.execute(text("UPDATE company_settings SET skattekonto_account = '2012' WHERE company_id = :c"), {"c": seed.firm_company_id})
  outcome = await skatteverket.create_skattekonto_transfer_draft(seed.operation(seed.firm_company_id), {"entry_date": "2026-09-01"})
  assert outcome.ok, outcome
  assert not outcome.dry_run
  return Posted(seed.firm_company_id, [str(outcome.data["journal_entry_id"])], [None])


async def depreciation_of_two(seed: Seed) -> Posted:
  return await depreciate(
    seed,
    [
      await insert_asset(seed, name="Fräsmaskin", acquired="2026-01-01", cost=100000, life_months=60),
      await insert_asset(seed, name="Server", acquired="2026-04-01", cost=36000, life_months=36),
    ],
  )


async def sale(seed: Seed) -> Posted:
  asset_id = await insert_asset(seed, name="Lastbil", acquired="2026-01-01", cost=60000, life_months=60)
  body = {"disposal_type": "sale", "disposed_at": "2026-06-30", "disposed_proceeds": 50000, "vat_treatment": "standard_25"}
  return await dispose(seed, asset_id, body)


async def scrapping(seed: Seed) -> Posted:
  asset_id = await insert_asset(seed, name="Kopiator", acquired="2026-02-01", cost=30000, life_months=36)
  return await dispose(seed, asset_id, {"disposal_type": "scrap", "disposed_at": "2026-09-30", "disposed_proceeds": 0})


async def depreciation_staged(seed: Seed) -> Posted:
  asset_id = await insert_asset(seed, name="Bärbar dator", acquired="2026-07-01", cost=24000, life_months=48)
  return await in_approval(lambda: depreciate(seed, [asset_id]))


DRAFTED_ROW = "skattekonto: one row drafted for review"
DRAFTED_TRANSFER = "skattekonto account: the transfer drafted when an enskild firma moves its skattekonto to 2012"
SALE = "assets: a sale with 25 % moms, depreciated to the disposal day"

FLOWS = [
  Flow("vat: quarterly settlement, moms att betala", vat_to_pay, [vat_settled("2026-03-31", 2000, "out")]),
  Flow(
    "vat: quarterly settlement, moms att återfå with öresutjämning, approved from a staged operation",
    vat_to_reclaim_staged,
    [vat_settled("2026-06-30", 4750, "in", STAGED)],
  ),
  Flow(
    "skattekonto: three settled rows booked in one batch",
    skattekonto_batch,
    [tax_account("2026-07-12", 1000, "out"), tax_account("2026-07-14", 1000, "in"), tax_account("2026-07-31", 12, "out")],
  ),
  Flow(DRAFTED_ROW, skattekonto_draft, [tax_account("2026-08-12", 1500, "out")]),
  Flow("skattekonto: a row approved from a staged operation", skattekonto_staged, [tax_account("2026-08-20", 3, "in", STAGED)]),
  Flow(
    DRAFTED_TRANSFER,
    skattekonto_account_transfer,
    [ExpectedEvent("ledger.manual", "se.tax.settlement", "2026-09-01", None, "se.skattekonto-account-transfer", 800, link_basis=None)],
  ),
  Flow("assets: annual planenlig avskrivning of two assets, one acquired mid-year", depreciation_of_two, [depreciated(20000), depreciated(9041)]),
  Flow(SALE, sale, [disposed("2026-06-30", 50000, "in")]),
  Flow("assets: scrapped (utrangering)", scrapping, [disposed("2026-09-30", 0)]),
  Flow("assets: avskrivning approved from a staged operation", depreciation_staged, [depreciated(3025, STAGED)]),
]
VERIFIKAT = sum(len(flow.events) for flow in FLOWS)


def fixture() -> dict[str, Any]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


async def dump_entries(session: AsyncSession, posted: Posted) -> list[dict[str, Any]]:
  """The verifikat a flow wrote, normalised: no ids, no timestamps."""
  return await rows(
    session,
    """
    SELECT je.voucher_series, je.voucher_number, je.entry_date::text AS entry_date, je.description, je.source_type, je.status, je.notes,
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
                    ORDER BY l.sort_order, l.account_number, l.debit_amount, l.credit_amount)
               FROM journal_entry_lines l
              WHERE l.journal_entry_id = je.id
           ), '[]'::jsonb) AS lines
      FROM journal_entries je
     WHERE je.company_id = :c AND je.id = ANY(CAST(:ids AS uuid[]))
     ORDER BY je.voucher_series, je.voucher_number, je.entry_date, je.created_at
    """,
    c=posted.company_id,
    ids=posted.entry_ids,
  )


async def register_of(seed: Seed) -> dict[str, Any]:
  """The skattekonto rows' links back and the assets' register rows, which the doors write with the verifikat."""
  session, c = seed.session, seed.company_id
  return {
    "skattekonto": await rows(
      session,
      """
      SELECT t.transaktionsdatum::text AS date, t.transaktionstext AS text, je.status AS entry_status, je.voucher_number
        FROM skattekonto_transactions t
        LEFT JOIN journal_entries je ON je.id = t.journal_entry_id
       WHERE t.company_id = :c
       ORDER BY t.transaktionsdatum, t.transaktionstext
      """,
      c=c,
    ),
    "schedules": await rows(
      session,
      """
      SELECT a.name, s.planned_depreciation::text AS planned, je.voucher_number
        FROM depreciation_schedules s
        JOIN assets a ON a.id = s.asset_id
        LEFT JOIN journal_entries je ON je.id = s.journal_entry_id
       WHERE s.company_id = :c
       ORDER BY a.name COLLATE "C"
      """,
      c=c,
    ),
    "assets": await rows(
      session,
      """
      SELECT a.name, a.disposed_at::text AS disposed_at, a.disposal_type, a.disposed_proceeds::text AS proceeds,
             a.disposed_proceeds_vat::text AS proceeds_vat, je.voucher_number AS disposal_voucher
        FROM assets a
        LEFT JOIN journal_entries je ON je.id = a.disposal_journal_entry_id
       WHERE a.company_id = :c
       ORDER BY a.name COLLATE "C"
      """,
      c=c,
    ),
  }


async def seed_firm(session: AsyncSession, user_id: UUID) -> UUID:
  company_id = await insert_company(session, user_id, name="Test Firma", entity_type="enskild_firma")
  await insert_company_member(session, company_id, user_id, "owner")
  await session.execute(
    text("INSERT INTO company_settings (user_id, company_id, entity_type) VALUES (:u, :c, 'enskild_firma')"), {"u": user_id, "c": company_id}
  )
  await insert_fiscal_period(session, user_id, company_id)
  return company_id


async def seed_all(session: AsyncSession) -> Seed:
  seeded = await seed_company(session)
  return Seed(session, seeded.user_id, seeded.company_id, seeded.fiscal_period_id, await seed_firm(session, seeded.user_id))


@dataclass
class FlowRun:
  seed: Seed
  dumps: list[dict[str, Any]]
  register: dict[str, Any]
  posted: list[Posted]

  @property
  def recorded(self) -> dict[str, Any]:
    return {"dumps": self.dumps, "register": self.register}


async def run_flow(seed: Seed, flow: Flow) -> Posted:
  return await as_user(lambda: flow.run(seed))


async def run_flows(session: AsyncSession) -> FlowRun:
  seed = await seed_all(session)
  dumps: list[dict[str, Any]] = []
  posted: list[Posted] = []
  for flow in FLOWS:
    result = await run_flow(seed, flow)
    entries = await dump_entries(session, result)
    assert len(entries) == len(result.entry_ids), f"{flow.name}: one verifikat per posting"
    posted.append(result)
    dumps.append({"flow": flow.name, "entries": entries})
  return FlowRun(seed, dumps, await register_of(seed), posted)


async def events_of(session: AsyncSession, companies: list[UUID]) -> list[dict[str, Any]]:
  """Every event of the companies with its links and the verifikat each points at."""
  return await rows(
    session,
    """
    SELECT e.id::text AS id, e.company_id, e.kind, e.category, e.occurred_on::text AS occurred_on, e.subject_type,
           e.subject_id::text AS subject_id, e.party_type, e.party_id::text AS party_id, e.currency, e.amount, e.amount_sek,
           e.tax_amounts, e.evidence, e.pending_operation_id::text AS pending_operation_id, e.actor_type, e.mapping_version,
           e.jurisdiction, l.role, l.journal_entry_id::text AS journal_entry_id, je.status AS entry_status
      FROM business_events e
      LEFT JOIN business_event_entries l ON l.business_event_id = e.id
      LEFT JOIN journal_entries je ON je.id = l.journal_entry_id
     WHERE e.company_id = ANY(:companies)
    """,
    companies=companies,
  )


async def link_counts(session: AsyncSession, companies: list[UUID]) -> dict[str, int]:
  """Every live verifikat of the companies (drafts included) with how many event links each has."""
  found = await rows(
    session,
    """
    SELECT je.id::text AS id, (SELECT count(*)::int FROM business_event_entries l WHERE l.journal_entry_id = je.id) AS links
      FROM journal_entries je
     WHERE je.company_id = ANY(:companies) AND je.status IN ('draft', 'posted', 'reversed')
    """,
    companies=companies,
  )
  return {row["id"]: row["links"] for row in found}


async def links_of(session: AsyncSession, entry_id: str) -> int:
  return await scalar(session, "SELECT count(*)::int FROM business_event_entries WHERE journal_entry_id = CAST(:e AS uuid)", e=entry_id)


async def last_voucher_number(session: AsyncSession, company_id: UUID) -> int:
  return await scalar(session, "SELECT coalesce(max(last_number), 0)::int FROM voucher_sequences WHERE company_id = :c", c=company_id)


async def fail_inserts(session: AsyncSession, table: Literal["business_events", "business_event_entries"]) -> Callable[[], Awaitable[None]]:
  """A trigger that refuses every insert into `table`, for the failure paths."""
  fn = f"pg_test_tax_assets_fail_{table}"
  await session.execute(
    text(f"CREATE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'pg-test: % refused', TG_TABLE_NAME; END; $$")
  )
  await session.execute(text(f"CREATE TRIGGER {fn} BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION {fn}()"))

  async def restore() -> None:
    await session.execute(text(f"DROP TRIGGER {fn} ON {table}"))
    await session.execute(text(f"DROP FUNCTION {fn}()"))

  return restore


class Attempts:
  """One posting per door for the failure paths, each on a row or an asset of its own."""

  def __init__(self, seed: Seed) -> None:
    self.seed = seed
    self.skattekonto_rows = 0
    self.assets = 0

  async def settle(self, quarter: int) -> Any:
    return await as_user(
      lambda: vat_settlement_booking.book_vat_settlement(self.seed.operation(), {"period_type": "quarterly", "year": 2026, "period": quarter})
    )

  async def skattekonto(self) -> tuple[dict[str, Any], str | None]:
    """The row's result, and the verifikat it is linked to."""
    seed = self.seed
    self.skattekonto_rows += 1
    n = self.skattekonto_rows
    row_id = await insert_skattekonto_row(seed, day=f"2026-0{(n % 9) + 1}-15", label="Kostnadsränta", amount=-(10 + n))
    result = await as_user(lambda: skattekonto_booking.bokfor_skattekonto_transactions_batch(seed.session, seed.company_id, seed.user_id, [row_id]))
    linked = await scalar(seed.session, "SELECT journal_entry_id::text FROM skattekonto_transactions WHERE id = CAST(:id AS uuid)", id=row_id)
    return result["results"][0], linked

  async def new_asset(self) -> str:
    self.assets += 1
    return await insert_asset(self.seed, name=f"Inventarie {self.assets}", acquired="2026-01-01", cost=12000 + self.assets, life_months=60)

  async def depreciate(self) -> list[str]:
    asset_id = await self.new_asset()
    result = await as_user(lambda: commit_depreciation(self.seed, [asset_id]))
    return [str(p["entry"]["id"]) for p in result["posted"]]

  async def dispose(self) -> str:
    asset_id = await self.new_asset()
    body = {"disposal_type": "scrap", "disposed_at": "2026-06-30", "disposed_proceeds": 0}
    return (await as_user(lambda: dispose(self.seed, asset_id, body))).entry_ids[0]

  async def post_through_every_door(self, quarter: int) -> list[str]:
    settled = await self.settle(quarter)
    assert settled.ok, settled
    booked, linked = await self.skattekonto()
    assert booked["ok"], booked
    assert linked is not None
    [depreciation] = await self.depreciate()
    return [str(settled.data["journal_entry_id"]), linked, depreciation, await self.dispose()]


@pytest.fixture
def posting_events(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
  """vi.stubEnv('POSTING_EVENTS', mode)."""
  return lambda mode: monkeypatch.setattr(settings, "POSTING_EVENTS", mode)


class TestPostingParityTaxAssets:
  async def test_books_the_flows_exactly_as_before_the_move_with_posting_events_off(self, session: AsyncSession, posting_events: Callable[[str], None]) -> None:
    posting_events("off")
    assert (await run_flows(session)).recorded == fixture()

  async def test_off_writes_no_business_event(self, session: AsyncSession, posting_events: Callable[[str], None]) -> None:
    posting_events("off")
    companies = (await run_flows(session)).seed.companies
    assert await events_of(session, companies) == []
    assert not any((await link_counts(session, companies)).values())

  async def test_books_the_same_verifikat_with_shadow_and_links_exactly_one_event_to_every_one_of_them(
    self, session: AsyncSession, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("off")
    off = await run_flows(session)
    posting_events("shadow")
    shadow = await run_flows(session)
    assert shadow.recorded == off.recorded
    assert shadow.recorded == fixture()

    companies = shadow.seed.companies
    flow_entries = {entry_id for posted in shadow.posted for entry_id in posted.entry_ids}
    assert len(flow_entries) == VERIFIKAT
    # Every verifikat the moved producers wrote has its event; the ones the flows book on top of (posted through the
    # engine directly) have none.
    counts = await link_counts(session, companies)
    assert flow_entries <= counts.keys()
    assert counts == {entry_id: int(entry_id in flow_entries) for entry_id in counts}

    events = await events_of(session, companies)
    assert len(events) == len(flow_entries)
    by_entry = {event["journal_entry_id"]: event for event in events}
    assert by_entry.keys() == flow_entries
    operations: set[str] = set()
    for flow, posted in zip(FLOWS, shadow.posted, strict=True):
      for expected, entry_id, subject_id in zip(flow.events, posted.entry_ids, posted.subject_ids, strict=True):
        event = by_entry[entry_id]
        operation = event["pending_operation_id"]
        assert {
          k: v for k, v in event.items() if k not in ("id", "journal_entry_id", "mapping_version", "pending_operation_id", "evidence", "tax_amounts")
        } == {
          "company_id": posted.company_id,
          "kind": expected.kind,
          "role": "produced",
          "category": expected.category,
          "occurred_on": expected.occurred_on,
          "subject_type": expected.subject_type,
          "subject_id": subject_id if expected.subject_type else None,
          "party_type": None,
          "party_id": None,
          "currency": "SEK",
          # Magnitudes, the same in SEK.
          "amount": expected.amount,
          "amount_sek": expected.amount,
          "jurisdiction": "SE",
          "actor_type": "user",
          # The drafts left for review carry their event already; the rest are posted.
          "entry_status": "draft" if flow.name in (DRAFTED_ROW, DRAFTED_TRANSFER) else "posted",
        }, flow.name
        assert event["evidence"].get("direction") == expected.direction, flow.name
        assert event["evidence"].get("link_basis") == expected.link_basis, flow.name
        assert (event["mapping_version"] or "").startswith(f"{expected.mapping_source}@"), f"{flow.name}: {event['mapping_version']}"
        if expected.link_basis == STAGED:
          # Inside the staged operation's approval the event names the operation.
          assert operation is not None, flow.name
          assert event["evidence"]["link_evidence"] == {"pending_operation_id": operation}, flow.name
          operations.add(operation)
        else:
          assert operation is None, flow.name
    assert len(operations) == 3

    # The sale's utgående moms, nothing on a scrapping or an avskrivning.
    [sale_entry] = shadow.posted[[flow.name for flow in FLOWS].index(SALE)].entry_ids
    assert by_entry[sale_entry]["tax_amounts"] == [{"tax": "vat", "treatment": "standard_25", "amount_sek": 10000}]
    assert [tax for entry_id, event in by_entry.items() if entry_id != sale_entry for tax in event["tax_amounts"]] == []

  async def test_shadow_posts_through_a_failed_event_or_link_write_and_strict_stops_before_a_voucher_number_is_drawn(
    self, session: AsyncSession, posting_events: Callable[[str], None]
  ) -> None:
    seed = await seed_all(session)
    company_id = seed.company_id
    # VAT activity in every quarter the attempts settle, posted before any count is taken.
    for quarter, day in ((1, "2026-02-10"), (2, "2026-05-10"), (3, "2026-08-10")):
      sold: list[Line] = [("1930", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250)]
      await as_user(lambda day=day, quarter=quarter, sold=sold: post_setup_entry(seed, company_id, day, f"Försäljning kvartal {quarter}", sold))
    attempts = Attempts(seed)

    tables: tuple[Literal["business_events", "business_event_entries"], ...] = ("business_events", "business_event_entries")
    for n, table in enumerate(tables):
      restore = await fail_inserts(session, table)

      # Shadow: every door posts, without its event (or its link).
      posting_events("shadow")
      before = await last_voucher_number(session, company_id)
      for entry_id in await attempts.post_through_every_door(n + 1):
        assert await links_of(session, entry_id) == 0
      assert await last_voucher_number(session, company_id) == before + 4

      # Strict: every door refuses before a voucher number is drawn, and what the door would have written beside the
      # verifikat is not written.
      posting_events("strict")
      drawn = await last_voucher_number(session, company_id)
      settled = await attempts.settle(n + 2)
      assert (settled.ok, settled.code) == (False, "VAT_SETTLEMENT_FAILED")
      booked, linked = await attempts.skattekonto()
      assert booked["ok"] is False
      assert linked is None
      for door in (attempts.depreciate, attempts.dispose):
        # The TS asserted only that the door rejects.
        with pytest.raises(Exception, match="refused|business_event"):
          await door()
      register = await rows(
        session,
        """
        SELECT a.disposed_at, (SELECT count(*)::int FROM depreciation_schedules s
                                WHERE s.asset_id = a.id AND s.journal_entry_id IS NOT NULL) AS posted
          FROM assets a WHERE a.company_id = :c AND a.name = ANY(:names)
        """,
        c=company_id,
        names=[f"Inventarie {attempts.assets - 1}", f"Inventarie {attempts.assets}"],
      )
      assert register == [{"disposed_at": None, "posted": 0}] * 2
      assert await last_voucher_number(session, company_id) == drawn
      await restore()

    # With nothing refused, strict posts with the event, the next numbers in the series: the refusals above left no gap.
    posting_events("strict")
    before = await last_voucher_number(session, company_id)
    posted = await attempts.post_through_every_door(3)
    assert await last_voucher_number(session, company_id) == before + 4
    for entry_id in posted:
      assert await links_of(session, entry_id) == 1
    assert await detect_voucher_gaps(session, company_id, seed.fiscal_period_id, "A") == []
