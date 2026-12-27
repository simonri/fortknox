"""Port of tests/pg/posting-parity-year-end.pg.test.ts: the posting port, steps 2g and 3. Booking output does not change
when the year-end block (bokslutsdispositioner, the close with its balansdagen revaluation, ingående balans and omföring,
the kontantmetod cut-off and the historical omföring repair) moves onto the port.

Each producer is driven through its real door on freshly seeded companies: an aktiebolag on faktureringsmetoden closes
2025 from the year-end wizard's two routes, an enskild firma on kontantmetoden closes 2025 from staged operations (one
carry per unpaid invoice, then the close into 2010), and a migrated aktiebolag gets the historical omföring of the 2099
its imported ingående balans still carries. Every verifikat a flow writes is dumped normalised with the fiscal periods,
the cut-off markers, the invoices' links and the staged operations, and compared with the committed fixture
(tests/fixtures/posting-parity-year-end.fixture.json), taken before these producers went through the port. With
POSTING_EVENTS=shadow the dump is the same and every verifikat has exactly one event. A failed event or link write still
posts under shadow; under strict every door stops before a voucher number is drawn, and no gap is left.

What is not real: the Riksbanken closing rate, fixed at 11.50 SEK per EUR, and, while they are stubs, agent's commit scope
and commit_pending_operation (its three year-end executors are below) and reports' trial balance (year_end_fakes). The
TS's PostgREST shim and its grammar assertion have no counterpart. Amounts are dumped through trim_scale (numeric '1000.0'
and '1000' are the same amount). The refusing triggers stand from the start and are switched on by a session setting,
where the TS created and dropped them: one transaction holds both the DDL and the postings.
"""

import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.accounts import account_backfill
from api.accounts.account_backfill import backfill_standard_bas_accounts
from api.agent import commit_scope
from api.agent import service as agent
from api.bookkeeping import engine, kontantmetod_cutoff, year_end_service
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.journal_rpc import detect_voucher_gaps
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.result_appropriation_repair import post_historical_result_repair
from api.bookkeeping.service import BookkeepingDatabaseError
from api.closing import tax_adjustments as closing_tax_adjustments
from api.currency import riksbanken
from api.models.user import User
from api.reports import tax_adjustments
from api.settings import settings
from api.tests.bookkeeping import test_pg_posting_parity_accruals as accruals_parity
from api.tests.bookkeeping.test_pg_posting_parity_accruals import last_voucher_number, rows
from api.tests.bookkeeping.year_end_fakes import install_year_end_fakes
from api.tests.closing.dispositions_books import snapshot
from api.tests.fixtures.payroll import insert_row
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_fiscal_period, scalar, set_active_company
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.salary import test_pg_posting_parity_payroll as payroll_parity
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-year-end.fixture.json"
USER = CommitActor(type="user")
USER_CREATED = "user_created"
STAGED = "agent_proposed_user_approved"
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

CUSTOMER_CARRY = "Kundfaktura F-10: obetald vid bokslut (kontantmetoden)"
SUPPLIER_CARRY = "Leverantörsfaktura L-1: obetald vid bokslut (kontantmetoden)"
OPENING_BALANCE = "Ingående balans 2026"
RESULT_APPROPRIATION = "Omföring av föregående års resultat (2099 → 2098)"

# What a door answers when the event or its link was refused: the engine operation that failed.
REFUSED_WRITE = "(record|link)_business_event"

type EventTable = Literal["business_events", "business_event_entries"]
EVENT_TABLES: tuple[EventTable, ...] = ("business_events", "business_event_entries")
type Line = tuple[str, int, int]


class DoorRefused(Exception):
  """A door that answered anything but success."""


@dataclass(frozen=True)
class World:
  session: AsyncSession
  client: httpx.AsyncClient
  user_id: UUID


@dataclass(frozen=True)
class Company:
  company_id: UUID
  # 2025, the year closed.
  closing: str
  # 2026, the year the ingående balans opens.
  next: str


@dataclass(frozen=True)
class Seed:
  """One owner and three companies: an aktiebolag on faktureringsmetoden, an enskild firma on kontantmetoden, and an
  aktiebolag migrated with an imported ingående balans for 2026 only."""

  world: World
  ab: Company
  ef: Company
  migrated_id: UUID
  migrated_period: str

  @property
  def session(self) -> AsyncSession:
    return self.world.session

  @property
  def companies(self) -> list[UUID]:
    return [self.ab.company_id, self.ef.company_id, self.migrated_id]


@dataclass(frozen=True)
class ExpectedEvent:
  """The business event shadow mode records for the verifikat of a flow with this description."""

  entry: str
  kind: str
  category: str | None
  occurred_on: str
  # The fiscal period the event names as subject.
  subject: Callable[[Seed], str]
  amount: int | None
  link_basis: str
  # The rule source mapping_version names.
  mapping_source: str
  tax_amounts: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class Flow:
  """One scripted booking through a real door, answering its company, and the event of each verifikat it writes."""

  name: str
  run: Callable[[Seed], Awaitable[UUID]]
  events: tuple[ExpectedEvent, ...]


async def as_user[T](fn: Callable[[], Awaitable[T]]) -> T:
  return await run_with_actor(USER, fn)


# ── the doors ────────────────────────────────────────────────────────────────────────────────────────────────────


async def post_route(world: World, company: Company, route: str, body: dict[str, Any] | None = None) -> None:
  """The wizard's route, as the signed-in owner in this company."""
  await set_active_company(world.session, world.user_id, company.company_id)
  response = await world.client.post(f"/bookkeeping/fiscal-periods/{company.closing}/{route}", json=body)
  if response.status_code != 200:
    raise DoorRefused(response.text)


async def stage_operation(world: World, company_id: UUID, operation_type: str, params: dict[str, Any]) -> dict[str, Any]:
  # clock_timestamp: the test is one transaction, and the register lists the operations in the order they were staged.
  [row] = await rows(
    world.session,
    """
    INSERT INTO pending_operations (user_id, company_id, operation_type, title, params, created_at)
    VALUES (:u, :c, :t, :t, CAST(:params AS jsonb), clock_timestamp()) RETURNING id, operation_type, params
    """,
    u=world.user_id,
    c=company_id,
    t=operation_type,
    params=json.dumps(params),
  )
  return row


async def commit(world: World, company_id: UUID, operation: Mapping[str, Any]) -> dict[str, Any]:
  return await agent.commit_pending_operation(
    world.session, world.user_id, company_id, operation, commit_method="user_accept", actor={"type": "user"}
  )


async def approve(world: World, company_id: UUID, operation: Mapping[str, Any]) -> dict[str, Any]:
  """Approve a staged operation as a person does."""
  result = await commit(world, company_id, operation)
  if result["status"] != "committed":
    raise DoorRefused(str(result))
  return result.get("data") or {}


async def no_tax_adjustments(*_: Any, **__: Any) -> dict[str, Any]:
  """loadTaxAdjustmentSnapshot for these books: no account in them is named as not deductible or not taxable."""
  return snapshot()


async def assess(session: AsyncSession, company: Company) -> tuple[kontantmetod_cutoff.KontantmetodCutoffAssessment, Any, str]:
  """What the cut-off would post now, with its fingerprint: what the MCP preview stages and the executor checks again."""
  period = {"id": company.closing, "period_start": "2025-01-01", "period_end": "2025-12-31"}
  assessment = await kontantmetod_cutoff.assess_kontantmetod_cutoff(session, company.company_id, period, None, "enskild_firma")
  previewed = await kontantmetod_cutoff.preview_paid_before_posting_corrections(
    session, company.company_id, assessment.collection.paid_before_posting, assessment.plans
  )
  fingerprint = kontantmetod_cutoff.cutoff_preview_fingerprint(
    collection=assessment.collection,
    lines=assessment.lines,
    entity_type="enskild_firma",
    period_end="2025-12-31",
    plans=assessment.plans,
    corrections=previewed.corrections,
    correction_refusals=previewed.refusals,
    acknowledged_filed_vat_periods=[],
    acknowledged_legacy_invoice_ids=[],
  )
  return assessment, previewed, fingerprint


async def stage_cutoff(world: World, company: Company) -> dict[str, Any]:
  """The kontantmetod cut-off as gnubok_post_kontantmetod_cutoff stages it: fingerprinted at staging."""
  _, _, fingerprint = await assess(world.session, company)
  params = {
    "fiscal_period_id": company.closing,
    "period_end": "2025-12-31",
    "entity_type": "enskild_firma",
    "acknowledge_filed_vat_periods": [],
    "acknowledge_legacy_invoice_ids": [],
    "manual_carries": [],
    "preview_fingerprint": fingerprint,
  }
  return await stage_operation(world, company.company_id, "post_kontantmetod_cutoff", params)


async def commit_pending_operation(
  session: AsyncSession, user_id: UUID, company_id: UUID, operation: Mapping[str, Any], *, commit_method: str, actor: Mapping[str, Any]
) -> dict[str, Any]:
  """commit.ts commitPendingOperation in brief: commitRunYearEnd, commitPostKontantmetodCutoff and
  commitSetOpeningBalances inside the operation's scope, and the status each outcome leaves on the operation."""
  params = operation["params"]

  def posting() -> dict[str, Any]:
    return {"linkBasis": link_basis_columns("user_created")}

  async def cutoff() -> dict[str, Any]:
    company = Company(company_id, params["fiscal_period_id"], "")
    assessment, previewed, fingerprint = await assess(session, company)
    assert fingerprint == params["preview_fingerprint"], "Reskontran har ändrats sedan förhandsgranskningen"
    correctable = {(c.side, c.invoice_id, c.entry_id) for c in previewed.corrections}
    result = await kontantmetod_cutoff.post_kontantmetod_cutoff(
      session,
      company_id,
      user_id,
      fiscal_period_id=company.closing,
      period_end=params["period_end"],
      plans=assessment.plans,
      paid_before_posting=[i for i in assessment.collection.paid_before_posting if (i.side, i.invoice_id, i.entry_id) in correctable],
      unknown_vat_treatment=assessment.collection.unknown_vat_treatment,
      stray_vat_on_zero_rate=assessment.collection.stray_vat_on_zero_rate,
      posting=posting,
    )
    return {
      "posted": [{"side": c.side, "journal_entry_id": c.entry_id} for c in result.posted],
      "compensated": [{"side": c.side, "journal_entry_id": c.entry_id, "storno_entry_id": c.storno_entry_id} for c in result.compensated],
      "corrected": [
        {"cash_entry_id": c.entry_id, "storno_entry_id": c.storno_entry_id, "correction_entry_id": c.correction_entry_id} for c in result.corrected
      ],
      "correction_failed": [{"cash_entry_id": c.entry_id, "code": c.code} for c in result.correction_failed],
      "remaining": result.remaining,
    }

  async def execute() -> dict[str, Any]:
    match operation["operation_type"]:
      case "post_kontantmetod_cutoff":
        return await cutoff()
      case "run_year_end":
        closed = await year_end_service.execute_year_end_closing(session, company_id, user_id, params["fiscal_period_id"], posting)
        return {"closing_entry_id": closed["closingEntry"]["id"], "opening_balance_entry_id": closed["openingBalanceEntry"]["id"]}
      case "set_opening_balances":
        entry = await year_end_service.generate_opening_balances(
          session, company_id, user_id, params["closed_period_id"], params["next_period_id"], posting
        )
        return {"opening_balance_entry_id": entry["id"]}
      case other:
        raise AssertionError(other)

  async def settle(status: str) -> None:
    await session.execute(text("UPDATE pending_operations SET status = :s, resolved_at = now() WHERE id = :id"), {"s": status, "id": operation["id"]})

  try:
    data = await commit_scope.run_in_operation_commit(str(operation["id"]), execute)
  except kontantmetod_cutoff.KontantmetodCutoffPartialError as error:
    await settle("failed_partial")
    return {"status": "failed", "error": str(error), "code": "partial_commit", "operation_status": "failed_partial"}
  except BookkeepingDatabaseError as error:
    await settle("rejected")
    return {"status": "failed", "error": f"{error.operation}: {error}", "operation_status": "rejected"}
  await settle("committed")
  return {"status": "committed", "data": data}


# ── the flows ────────────────────────────────────────────────────────────────────────────────────────────────────


async def _dispositions(seed: Seed) -> UUID:
  await post_route(seed.world, seed.ab, "bokslutsdispositioner", {"items": [{"kind": "bolagsskatt"}, {"kind": "periodiseringsfond_avsattning"}]})
  return seed.ab.company_id


async def _year_end(seed: Seed) -> UUID:
  await post_route(seed.world, seed.ab, "year-end")
  return seed.ab.company_id


async def _cutoff(seed: Seed) -> UUID:
  data = await approve(seed.world, seed.ef.company_id, await stage_cutoff(seed.world, seed.ef))
  assert (data["compensated"], data["corrected"], data["correction_failed"], data["remaining"]) == ([], [], [], 0)
  assert len(data["posted"]) == 2
  return seed.ef.company_id


async def _ef_year_end(seed: Seed) -> UUID:
  staged = await stage_operation(seed.world, seed.ef.company_id, "run_year_end", {"fiscal_period_id": seed.ef.closing})
  await approve(seed.world, seed.ef.company_id, staged)
  return seed.ef.company_id


async def _repair(seed: Seed) -> UUID:
  assessment, entry = await post_historical_result_repair(seed.session, seed.migrated_id, seed.world.user_id, seed.migrated_period)
  assert assessment.status == "safe", assessment
  assert entry is not None
  return seed.migrated_id


def _ab_closing(seed: Seed) -> str:
  return seed.ab.closing


def _ab_next(seed: Seed) -> str:
  return seed.ab.next


def _ef_closing(seed: Seed) -> str:
  return seed.ef.closing


def _vat(treatment: str | None, amount: int) -> list[dict[str, Any]]:
  return [{"tax": "vat", "treatment": treatment, "amount_sek": amount}]


_APPROPRIATIONS = ("year_end.closing", "se.closing.appropriations", "2025-12-31", _ab_closing)
_REVALUED = ("ledger.currency_revaluation", "finance.banking")

FLOWS = (
  Flow(
    "aktiebolag: bokslutsdispositioner from the year-end wizard (periodiseringsfond, then bolagsskatt)",
    _dispositions,
    (
      ExpectedEvent(
        "Bokslutsdisposition: Avsättning till periodiseringsfond 2025", *_APPROPRIATIONS, 20250, USER_CREATED, "se.year-end-dispositions"
      ),
      ExpectedEvent("Bokslutsdisposition: Bolagsskatt 20,6 %", *_APPROPRIATIONS, 12515, USER_CREATED, "se.year-end-dispositions"),
    ),
  ),
  Flow(
    "aktiebolag: the year-end close from the wizard (balansdagen revaluation, bokslutsverifikation, ingående balans, omföring)",
    _year_end,
    (
      ExpectedEvent(
        "Omvärdering utländsk valuta 2025-12-31", *_REVALUED, "2025-12-31", _ab_closing, 500, USER_CREATED, "se.currency-revaluation"
      ),
      # The close turns the revaluation back on the next year's first day (accounted#58).
      ExpectedEvent(
        "Återföring omvärdering utländsk valuta 2025-12-31", *_REVALUED, "2026-01-01", _ab_next, 500, USER_CREATED, "se.currency-revaluation"
      ),
      ExpectedEvent("Årsbokslut 2025", "year_end.closing", None, "2025-12-31", _ab_closing, 48735, USER_CREATED, "se.year-end-closing"),
      ExpectedEvent(OPENING_BALANCE, "ledger.opening_balance", None, "2026-01-01", _ab_next, None, USER_CREATED, "se.opening-balance"),
      ExpectedEvent(
        RESULT_APPROPRIATION, "year_end.result_appropriated", None, "2026-01-01", _ab_next, 48735, USER_CREATED, "se.result-appropriation"
      ),
    ),
  ),
  Flow(
    "enskild firma: the kontantmetod cut-off approved from a staged operation (one carry per unpaid invoice, linked to it)",
    _cutoff,
    (
      ExpectedEvent(
        CUSTOMER_CARRY, "year_end.closing", None, "2025-12-31", _ef_closing, 10000, STAGED, "se.kontantmetod-cutoff", _vat("standard_25", 2000)
      ),
      ExpectedEvent(SUPPLIER_CARRY, "year_end.closing", None, "2025-12-31", _ef_closing, 2500, STAGED, "se.kontantmetod-cutoff", _vat(None, 500)),
    ),
  ),
  Flow(
    "enskild firma: the year-end close approved from a staged operation (into 2010, no omföring)",
    _ef_year_end,
    (
      ExpectedEvent("Årsbokslut 2025", "year_end.closing", None, "2025-12-31", _ef_closing, 12000, STAGED, "se.year-end-closing"),
      ExpectedEvent(OPENING_BALANCE, "ledger.opening_balance", None, "2026-01-01", lambda seed: seed.ef.next, None, STAGED, "se.opening-balance"),
    ),
  ),
  Flow(
    "migrated aktiebolag: the historical omföring of the 2099 its imported ingående balans carries",
    _repair,
    (
      ExpectedEvent(
        RESULT_APPROPRIATION,
        "year_end.result_appropriated",
        None,
        "2026-01-01",
        lambda seed: seed.migrated_period,
        25000,
        "system_derived",
        "se.result-appropriation",
      ),
    ),
  ),
)
DISPOSITIONS, YEAR_END, CUTOFF, EF_YEAR_END, REPAIR = FLOWS


async def run_flow(seed: Seed, flow: Flow) -> UUID:
  return await as_user(lambda: flow.run(seed))


# ── what the flows wrote ─────────────────────────────────────────────────────────────────────────────────────────


async def entry_ids_of(session: AsyncSession, company_id: UUID) -> set[str]:
  return {row["id"] for row in await rows(session, "SELECT id::text AS id FROM journal_entries WHERE company_id = :c", c=company_id)}


async def dump_entries(session: AsyncSession, company_id: UUID, entry_ids: set[str]) -> list[dict[str, Any]]:
  """The verifikat a flow wrote, in series and number order, normalised: no ids but the entry's own (the repair's note
  names its underlag's id, read as <id>), no timestamps. The bokslutsverifikation and the ingående balans list their
  accounts in the order the trial balance reads them back, so lines are compared in account, amount, text and dimension
  order."""
  return await rows(
    session,
    """
    SELECT je.id::text AS id, je.voucher_series, je.voucher_number, je.entry_date::text AS entry_date, je.description,
           je.source_type, je.status,
           regexp_replace(je.notes, '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', '<id>', 'g') AS notes,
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
                      'dimensions', l.dimensions)
                    ORDER BY l.account_number, l.debit_amount, l.credit_amount, l.line_description, l.dimensions::text)
               FROM journal_entry_lines l
              WHERE l.journal_entry_id = je.id
           ), '[]'::jsonb) AS lines
      FROM journal_entries je
     WHERE je.company_id = :c AND je.id = ANY(CAST(:ids AS uuid[]))
     ORDER BY je.voucher_series, je.voucher_number NULLS LAST, je.entry_date, je.created_at
    """,
    c=company_id,
    ids=list(entry_ids),
  )


def without_ids(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [{key: value for key, value in entry.items() if key != "id"} for entry in entries]


async def register_of(seed: Seed) -> dict[str, Any]:
  """The fiscal periods, the cut-off markers, the invoices' links to their carries and the staged operations, which the
  doors write with the verifikat."""
  session = seed.session
  return {
    "periods": await rows(
      session,
      """
      SELECT CASE p.company_id WHEN :ab THEN 'aktiebolag' WHEN :ef THEN 'enskild firma' ELSE 'migrated' END AS company,
             p.name, p.is_closed, p.locked_at IS NOT NULL AS locked, p.continuity_verified,
             c.voucher_series || c.voucher_number AS closing_voucher, o.voucher_series || o.voucher_number AS opening_voucher
        FROM fiscal_periods p
        LEFT JOIN journal_entries c ON c.id = p.closing_entry_id
        LEFT JOIN journal_entries o ON o.id = p.opening_balance_entry_id
       WHERE p.company_id = ANY(:companies)
       ORDER BY 1, p.period_start
      """,
      ab=seed.ab.company_id,
      ef=seed.ef.company_id,
      companies=seed.companies,
    ),
    "cutoffMarkers": await rows(
      session,
      """
      SELECT m.kind, je.voucher_series || je.voucher_number AS voucher, je.status
        FROM kontantmetod_cutoff_entries m
        JOIN journal_entries je ON je.id = m.journal_entry_id
       WHERE m.company_id = :c
       ORDER BY m.kind
      """,
      c=seed.ef.company_id,
    ),
    "invoiceLinks": await rows(
      session,
      """
      SELECT 'customer' AS side, i.invoice_number AS reference, je.voucher_series || je.voucher_number AS voucher
        FROM invoices i
        LEFT JOIN journal_entries je ON je.id = i.journal_entry_id
       WHERE i.company_id = :c
      UNION ALL
      SELECT 'supplier', s.supplier_invoice_number, je.voucher_series || je.voucher_number
        FROM supplier_invoices s
        LEFT JOIN journal_entries je ON je.id = s.registration_journal_entry_id
       WHERE s.company_id = :c
       ORDER BY 1, 2
      """,
      c=seed.ef.company_id,
    ),
    "operations": await rows(
      session, "SELECT operation_type, status FROM pending_operations WHERE company_id = ANY(:companies) ORDER BY created_at", companies=seed.companies
    ),
  }


async def event_links(session: AsyncSession, companies: list[UUID]) -> list[dict[str, Any]]:
  """Every event of the companies, once per link, with the status of the verifikat each link points at."""
  return [{"company_id": c, **link} for c in companies for link in await accruals_parity.event_links(session, c)]


async def link_counts(session: AsyncSession, companies: list[UUID]) -> dict[str, int]:
  """Every verifikat of the companies with how many event links it has."""
  return {entry_id: links for c in companies for entry_id, links in (await accruals_parity.link_counts(session, c)).items()}


async def entries_of(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """The company's verifikat by description and status, as the ledger holds them."""
  return await rows(session, "SELECT id::text AS id, description, status FROM journal_entries WHERE company_id = :c", c=company_id)


async def drawn_numbers(seed: Seed) -> list[int]:
  return [await last_voucher_number(seed.session, company_id) for company_id in seed.companies]


async def period_state(session: AsyncSession, period_id: str) -> dict[str, bool]:
  [row] = await rows(session, "SELECT is_closed, locked_at IS NOT NULL AS locked FROM fiscal_periods WHERE id = CAST(:p AS uuid)", p=period_id)
  return row


async def assert_no_voucher_gaps(session: AsyncSession, companies: list[UUID]) -> None:
  """Every series of every year of the companies has no gap."""
  found = await rows(
    session,
    """
    SELECT DISTINCT company_id, fiscal_period_id, voucher_series FROM journal_entries
     WHERE company_id = ANY(:companies) AND voucher_series IS NOT NULL
    """,
    companies=companies,
  )
  assert found
  for row in found:
    assert await detect_voucher_gaps(session, row["company_id"], row["fiscal_period_id"], row["voucher_series"]) == [], row


# ── the books ────────────────────────────────────────────────────────────────────────────────────────────────────


async def post_setup_entry(
  world: World, company_id: UUID, period_id: str, entry_date: str, description: str, lines: list[Line], **columns: Any
) -> str:
  """A verifikat the flows close on top of: posted through the engine directly, never dumped, never linked."""
  entry = await as_user(
    lambda: engine.create_journal_entry(
      world.session,
      company_id,
      world.user_id,
      {
        "fiscal_period_id": period_id,
        "entry_date": entry_date,
        "description": description,
        "source_type": "manual",
        **columns,
        "lines": [{"account_number": account, "debit_amount": debit, "credit_amount": credit} for account, debit, credit in lines],
      },
    )
  )
  return str(entry["id"])


async def insert_company_with_settings(world: World, name: str, entity_type: str, accounting_method: str) -> UUID:
  company_id = await insert_company(world.session, world.user_id, name=name, entity_type=entity_type)
  await insert_company_member(world.session, company_id, world.user_id, "owner")
  owner = {"user_id": world.user_id, "company_id": company_id}
  await insert_row(world.session, "company_settings", {**owner, "entity_type": entity_type, "accounting_method": accounting_method, "vat_registered": True})
  return company_id


async def insert_year(world: World, company_id: UUID, year: int) -> str:
  period = {"name": str(year), "period_start": date(year, 1, 1), "period_end": date(year, 12, 31)}
  return str(await insert_fiscal_period(world.session, world.user_id, company_id, **period))


async def insert_books(world: World, name: str, entity_type: str, accounting_method: str) -> Company:
  company_id = await insert_company_with_settings(world, name, entity_type, accounting_method)
  return Company(company_id, await insert_year(world, company_id, 2025), await insert_year(world, company_id, 2026))


async def insert_invoice(world: World, company_id: UUID, customer: tuple[str, str], **columns: Any) -> UUID:
  """A sent customer invoice and its customer (name, type)."""
  owner = {"user_id": world.user_id, "company_id": company_id}
  customer_id, invoice_id = uuid4(), uuid4()
  await insert_row(world.session, "customers", {"id": customer_id, **owner, "name": customer[0], "customer_type": customer[1]})
  row = {"id": invoice_id, **owner, "customer_id": customer_id, "status": "sent", "document_type": "invoice", **columns}
  await insert_row(world.session, "invoices", row)
  return invoice_id


def unpaid_at_year_end(number: str) -> dict[str, Any]:
  """8 000 kr plus 25 % moms, sent in December and due in January."""
  return {
    "invoice_number": number,
    "invoice_date": date(2025, 12, 15),
    "due_date": date(2026, 1, 14),
    "currency": "SEK",
    "subtotal": 8000,
    "vat_amount": 2000,
    "total": 10000,
    "vat_treatment": "standard_25",
  }


async def seed_all(world: World) -> Seed:
  """The books each company closes: an aktiebolag's year with sales, rent and an open EUR receivable booked at 11.00; an
  enskild firma's cash year with an unpaid customer invoice and an unpaid supplier invoice at 31 December; and a migrated
  aktiebolag whose imported 2026 ingående balans still carries the 2025 result on 2099."""
  session, user_id = world.session, world.user_id
  ab = await insert_books(world, "Test AB", "aktiebolag", "accrual")
  ef = await insert_books(world, "Test Firma", "enskild_firma", "cash")
  migrated_id = await insert_company_with_settings(world, "Migrerat AB", "aktiebolag", "accrual")
  migrated_period = await insert_year(world, migrated_id, 2026)

  sale: list[Line] = [("1930", 125000, 0), ("3001", 0, 100000), ("2611", 0, 25000)]
  rent: list[Line] = [("5010", 30000, 0), ("2641", 7500, 0), ("1930", 0, 37500)]
  await post_setup_entry(world, ab.company_id, ab.closing, "2025-01-02", "Aktiekapital", [("1930", 25000, 0), ("2081", 0, 25000)])
  await post_setup_entry(world, ab.company_id, ab.closing, "2025-03-10", "Försäljning konsulttjänster", sale)
  await post_setup_entry(world, ab.company_id, ab.closing, "2025-04-10", "Lokalhyra", rent)
  await post_setup_entry(world, ab.company_id, ab.closing, "2025-11-20", "Faktura F-1 EUR 1 000 till 11,00", [("1510", 11000, 0), ("3001", 0, 11000)])

  cash_sale: list[Line] = [("1930", 12500, 0), ("3001", 0, 10000), ("2611", 0, 2500)]
  material: list[Line] = [("4010", 4000, 0), ("2641", 1000, 0), ("1930", 0, 5000)]
  await post_setup_entry(world, ef.company_id, ef.closing, "2025-02-10", "Kontantförsäljning", cash_sale)
  await post_setup_entry(world, ef.company_id, ef.closing, "2025-05-10", "Material", material)

  imported: list[Line] = [("1930", 50000, 0), ("2081", 0, 25000), ("2099", 0, 25000)]
  ib = await post_setup_entry(world, migrated_id, migrated_period, "2026-01-01", OPENING_BALANCE, imported, source_type="opening_balance")
  await session.execute(
    text("UPDATE fiscal_periods SET opening_balance_entry_id = CAST(:e AS uuid) WHERE id = CAST(:p AS uuid)"), {"e": ib, "p": migrated_period}
  )

  # The aktiebolag's open EUR receivable, booked above at 11.00.
  await insert_invoice(
    world,
    ab.company_id,
    ("Kunde GmbH", "eu_business"),
    invoice_number="F-1",
    invoice_date=date(2025, 11, 20),
    due_date=date(2025, 12, 20),
    currency="EUR",
    exchange_rate=Decimal("11.0"),
    subtotal=1000,
    vat_amount=0,
    total=1000,
    vat_treatment="reverse_charge",
  )

  # The enskild firma's unpaid customer and supplier invoices at 31 December.
  await insert_invoice(world, ef.company_id, ("Kund AB", "swedish_business"), **unpaid_at_year_end("F-10"))
  owner = {"user_id": user_id, "company_id": ef.company_id}
  supplier_id, supplier_invoice_id = uuid4(), uuid4()
  await insert_row(session, "suppliers", {"id": supplier_id, **owner, "name": "Byggvaror AB"})
  await insert_row(
    session,
    "supplier_invoices",
    {
      "id": supplier_invoice_id,
      **owner,
      "supplier_id": supplier_id,
      "arrival_number": 1,
      "supplier_invoice_number": "L-1",
      "invoice_date": date(2025, 12, 20),
      "due_date": date(2026, 1, 19),
      "status": "registered",
      "currency": "SEK",
      "subtotal": 2000,
      "vat_amount": 500,
      "total": 2500,
      "remaining_amount": 2500,
    },
  )
  await insert_row(
    session,
    "supplier_invoice_items",
    {
      "supplier_invoice_id": supplier_invoice_id,
      "description": "Byggmaterial",
      "quantity": 1,
      "unit_price": 2000,
      "line_total": 2000,
      "account_number": "4010",
      "vat_rate": Decimal("0.25"),
      "vat_amount": 500,
    },
  )

  # The migrated aktiebolag's chart holds both accounts the repair moves between, active (posting the ingående balans
  # added 2099 already).
  for account, name in (("2098", "Vinst eller förlust från föregående år"), ("2099", "Årets resultat")):
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
        VALUES (:u, :c, :account, :name, 2, 'equity', 'credit', true)
        ON CONFLICT (company_id, account_number) DO UPDATE SET is_active = true
      """),
      {"u": user_id, "c": migrated_id, "account": account, "name": name},
    )
  return Seed(world, ab, ef, migrated_id, migrated_period)


@dataclass(frozen=True)
class FlowRun:
  seed: Seed
  register: dict[str, Any]
  # The company and the verifikat of each flow, with their ids.
  posted: list[tuple[UUID, list[dict[str, Any]]]]

  @property
  def recorded(self) -> dict[str, Any]:
    dumps = [{"flow": flow.name, "entries": without_ids(entries)} for flow, (_, entries) in zip(FLOWS, self.posted, strict=True)]
    return {"dumps": dumps, "register": self.register}


async def run_flows(world: World) -> FlowRun:
  seed = await seed_all(world)
  posted: list[tuple[UUID, list[dict[str, Any]]]] = []
  for flow in FLOWS:
    before = {company_id: await entry_ids_of(world.session, company_id) for company_id in seed.companies}
    company_id = await run_flow(seed, flow)
    entries = await dump_entries(world.session, company_id, await entry_ids_of(world.session, company_id) - before[company_id])
    assert entries, f"{flow.name}: the flow wrote a verifikat"
    posted.append((company_id, entries))
  return FlowRun(seed, await register_of(seed), posted)


def fixture() -> dict[str, Any]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


# ── refusals ─────────────────────────────────────────────────────────────────────────────────────────────────────


@asynccontextmanager
async def refusing(session: AsyncSession, what: Literal["business_events", "business_event_entries", "event_kind", "carry_marker"], value: str = "%") -> AsyncIterator[None]:
  """While the block runs the database refuses every insert into an event table (a link: only to a verifikat whose
  description matches the LIKE pattern), every business event of one kind, or a supplier invoice's cut-off marker."""
  statement = text("SELECT set_config(:name, :value, false)")
  await session.execute(statement, {"name": f"pgtest.refuse_{what}", "value": value})
  try:
    yield
  finally:
    await session.execute(statement, {"name": f"pgtest.refuse_{what}", "value": ""})


_REFUSALS: dict[str, str] = {
  "business_events": """
    coalesce(current_setting('pgtest.refuse_business_events', true), '') <> ''
    OR NEW.kind = current_setting('pgtest.refuse_event_kind', true)
  """,
  "business_event_entries": """
    EXISTS (SELECT 1 FROM journal_entries je
             WHERE je.id = NEW.journal_entry_id AND je.description LIKE nullif(current_setting('pgtest.refuse_business_event_entries', true), ''))
  """,
  "kontantmetod_cutoff_entries": """
    coalesce(current_setting('pgtest.refuse_carry_marker', true), '') <> '' AND NEW.supplier_invoice_id IS NOT NULL
  """,
}


@pytest_asyncio.fixture
async def world(session: AsyncSession, client: httpx.AsyncClient, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  """The signed-in owner's session with the refusing triggers (`refusing` switches them on), the fixed closing rate and
  the owners' stand-ins in place."""
  for table, condition in _REFUSALS.items():
    await session.execute(
      text(f"""
        CREATE FUNCTION pg_test_year_end_refuse_{table}() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF {condition} THEN RAISE EXCEPTION 'pg-test: % refused', TG_TABLE_NAME; END IF;
          RETURN NEW;
        END; $$
      """)
    )
    await session.execute(
      text(f"CREATE TRIGGER pg_test_year_end_refuse BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION pg_test_year_end_refuse_{table}()")
    )

  async def fetch_exchange_rate(currency: str, day: str | date | None = None, _session: Any = None) -> riksbanken.ExchangeRate:
    return riksbanken.ExchangeRate(currency=currency, rate=Decimal("11.5"), date=str(day))

  monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fetch_exchange_rate)
  install_year_end_fakes(monkeypatch)
  # The year-end suite's fakes switch the on-demand BAS accounts off; these companies start without a chart and need them.
  monkeypatch.setattr(account_backfill, "backfill_standard_bas_accounts", backfill_standard_bas_accounts)
  if payroll_parity._is_stub(commit_scope.run_in_operation_commit):
    monkeypatch.setattr(commit_scope, "run_in_operation_commit", payroll_parity.run_in_operation_commit)
    monkeypatch.setattr(commit_scope, "committing_operation_id", payroll_parity._committing.get)
  fake_if_stubbed(monkeypatch, agent, "commit_pending_operation", commit_pending_operation)
  if payroll_parity._is_stub(tax_adjustments.build_tax_adjustment_items):
    monkeypatch.setattr(closing_tax_adjustments, "load_tax_adjustment_snapshot", no_tax_adjustments)
  return World(session, client, user.id)


@pytest.fixture
def posting_events(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
  """vi.stubEnv('POSTING_EVENTS', mode)."""
  return lambda mode: monkeypatch.setattr(settings, "POSTING_EVENTS", mode)


class TestPostingParityYearEnd:
  async def test_books_the_flows_exactly_as_before_the_move_with_posting_events_off(self, world: World, posting_events: Callable[[str], None]) -> None:
    posting_events("off")
    assert (await run_flows(world)).recorded == fixture()

  async def test_off_writes_no_business_event(self, world: World, posting_events: Callable[[str], None]) -> None:
    posting_events("off")
    companies = (await run_flows(world)).seed.companies
    assert await event_links(world.session, companies) == []
    assert not any((await link_counts(world.session, companies)).values())

  async def test_books_the_same_verifikat_with_shadow_and_links_exactly_one_event_to_every_one_of_them(
    self, world: World, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("off")
    off = await run_flows(world)
    posting_events("shadow")
    shadow = await run_flows(world)
    assert shadow.recorded == off.recorded
    assert shadow.recorded == fixture()

    seed = shadow.seed
    flow_entries = {entry["id"] for _, entries in shadow.posted for entry in entries}
    assert len(flow_entries) == sum(len(flow.events) for flow in FLOWS)
    # Every verifikat the moved producers wrote has its event; the ones the flows close on top of (posted through the
    # engine directly) have none.
    counts = await link_counts(world.session, seed.companies)
    assert counts == {entry_id: int(entry_id in flow_entries) for entry_id in counts}
    assert flow_entries <= counts.keys()

    links = await event_links(world.session, seed.companies)
    # One event per verifikat: the close posts them one by one.
    assert len({link["id"] for link in links}) == len(flow_entries)
    operations: set[str] = set()
    for flow, (company_id, entries) in zip(FLOWS, shadow.posted, strict=True):
      assert sorted(entry["description"] for entry in entries) == sorted(expected.entry for expected in flow.events), flow.name
      for expected in flow.events:
        label = f"{flow.name}: {expected.entry}"
        [entry_id] = [entry["id"] for entry in entries if entry["description"] == expected.entry]
        [event] = [link for link in links if link["journal_entry_id"] == entry_id]
        fields = {
          "company_id": company_id,
          "kind": expected.kind,
          "role": "produced",
          "category": expected.category,
          "occurred_on": expected.occurred_on,
          "subject_type": "fiscal_period",
          "subject_id": expected.subject(seed),
          "party_type": None,
          "party_id": None,
          "currency": None if expected.amount is None else "SEK",
          # Magnitudes, the same in SEK.
          "amount": expected.amount,
          "amount_sek": expected.amount,
          "tax_amounts": expected.tax_amounts,
          "jurisdiction": "SE",
          "actor_type": "user",
          "entry_status": "posted",
        }
        assert {key: event[key] for key in fields} == fields, label
        assert event["evidence"]["link_basis"] == expected.link_basis, label
        assert (event["mapping_version"] or "").startswith(f"{expected.mapping_source}@"), f"{label}: {event['mapping_version']}"
        operation_id = event["pending_operation_id"]
        if expected.link_basis == STAGED:
          # Inside the staged operation's approval the event names the operation.
          assert UUID_RE.fullmatch(operation_id or ""), label
          assert event["evidence"]["link_evidence"] == {"pending_operation_id": operation_id}, label
          operations.add(operation_id)
        else:
          assert operation_id is None, label
          assert "link_evidence" not in event["evidence"], label
    # The cut-off and the close of the enskild firma, each its own operation.
    assert len(operations) == 2

  # The TS's fourth case is one long test over six fresh seeds; each seed is a test of its own here.

  @pytest.mark.parametrize("table", EVENT_TABLES)
  async def test_shadow_posts_through_a_failed_event_or_link_write(self, table: EventTable, world: World, posting_events: Callable[[str], None]) -> None:
    posting_events("shadow")
    seed = await seed_all(world)
    before = await drawn_numbers(seed)
    async with refusing(world.session, table):
      for flow in FLOWS:
        await run_flow(seed, flow)
    assert [after - n for after, n in zip(await drawn_numbers(seed), before, strict=True)] == [7, 4, 1]
    assert not any((await link_counts(world.session, seed.companies)).values())

  @pytest.mark.parametrize("table", EVENT_TABLES)
  async def test_strict_stops_every_door_before_a_voucher_number_is_drawn(
    self, table: EventTable, world: World, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("strict")
    seed = await seed_all(world)
    drawn = await drawn_numbers(seed)
    async with refusing(world.session, table):
      for flow in (DISPOSITIONS, YEAR_END, CUTOFF):
        with pytest.raises(DoorRefused, match=REFUSED_WRITE):
          await run_flow(seed, flow)
      # The close stopped at its first verifikat, the revaluation: the year is neither locked nor closed.
      assert await period_state(world.session, seed.ab.closing) == {"is_closed": False, "locked": False}
      with pytest.raises(BookkeepingDatabaseError) as repair:
        await run_flow(seed, REPAIR)
      assert re.fullmatch(REFUSED_WRITE, repair.value.operation)
    assert await drawn_numbers(seed) == drawn
    posted = [sum(entry["status"] == "posted" for entry in await entries_of(world.session, company_id)) for company_id in seed.companies]
    assert posted == [4, 2, 1]

    # The enskild firma's close, once its cut-off is booked (in shadow), stops before its first number too.
    async with refusing(world.session, table):
      posting_events("shadow")
      await run_flow(seed, CUTOFF)
      posting_events("strict")
      before_close = await last_voucher_number(world.session, seed.ef.company_id)
      with pytest.raises(DoorRefused, match=REFUSED_WRITE):
        await run_flow(seed, EF_YEAR_END)
    assert await last_voucher_number(world.session, seed.ef.company_id) == before_close
    assert await period_state(world.session, seed.ef.closing) == {"is_closed": False, "locked": False}

  async def test_a_link_refused_on_the_second_carry_leaves_the_first_and_ends_failed_partial(
    self, world: World, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("strict")
    seed = await seed_all(world)
    session, company_id = world.session, seed.ef.company_id
    async with refusing(session, "business_event_entries", "Leverantörsfaktura L-1:%"):
      operation = await stage_cutoff(world, seed.ef)
      result = await as_user(lambda: commit(world, company_id, operation))
    assert (result["status"], result["operation_status"]) == ("failed", "failed_partial")

    entries = await entries_of(session, company_id)
    [customer_carry] = [entry for entry in entries if entry["description"] == CUSTOMER_CARRY]
    assert customer_carry["status"] == "posted"
    # The supplier's carry is gone with its savepoint (the TS left it as a cancelled draft without a number), and the
    # supplier invoice stays open for the next run.
    assert [entry for entry in entries if entry["description"] == SUPPLIER_CARRY] == []
    links = (await register_of(seed))["invoiceLinks"]
    assert [(link["side"], link["voucher"] is not None) for link in links] == [("customer", True), ("supplier", False)]
    [linked] = [link for link in await event_links(session, [company_id]) if link["journal_entry_id"] == customer_carry["id"]]
    assert (linked["kind"], linked["role"]) == ("year_end.closing", "produced")
    await assert_no_voucher_gaps(session, [company_id])

  async def test_a_carry_the_database_refuses_to_link_to_its_invoice_is_stornoed_through_the_port(
    self, world: World, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("strict")
    seed = await seed_all(world)
    session, company_id = world.session, seed.ef.company_id
    operation = await stage_cutoff(world, seed.ef)
    async with refusing(session, "carry_marker"):
      data = await as_user(lambda: approve(world, company_id, operation))
    [compensated] = data["compensated"]
    assert compensated["side"] == "supplier"
    assert UUID_RE.fullmatch(str(compensated["storno_entry_id"]))

    [carry] = [entry for entry in await entries_of(session, company_id) if entry["description"] == SUPPLIER_CARRY]
    assert carry["status"] == "reversed"
    links = await event_links(session, [company_id])
    [storno] = [link for link in links if link["kind"] == "ledger.storno"]
    assert UUID_RE.fullmatch(storno["pending_operation_id"] or "")
    fields = {
      "role": "reversal",
      "journal_entry_id": str(compensated["storno_entry_id"]),
      "subject_type": "fiscal_period",
      "subject_id": seed.ef.closing,
      "entry_status": "posted",
    }
    assert {key: storno[key] for key in fields} == fields
    assert storno["evidence"]["link_basis"] == "system_derived"
    assert storno["evidence"]["link_evidence"] == {"pending_operation_id": storno["pending_operation_id"]}
    [produced] = [link for link in links if link["journal_entry_id"] == carry["id"]]
    assert (produced["kind"], produced["role"]) == ("year_end.closing", "produced")
    await assert_no_voucher_gaps(session, [company_id])

  async def test_an_opening_balance_refused_after_the_year_closed_is_booked_again_through_its_own_door(
    self, world: World, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("strict")
    seed = await seed_all(world)
    session, company_id = world.session, seed.ab.company_id
    await run_flow(seed, DISPOSITIONS)
    async with refusing(session, "business_event_entries", "Ingående balans%"):
      with pytest.raises(DoorRefused, match=REFUSED_WRITE):
        await run_flow(seed, YEAR_END)
    assert await period_state(session, seed.ab.closing) == {"is_closed": True, "locked": True}
    entries = await entries_of(session, company_id)
    assert [entry["status"] for entry in entries if entry["description"] == OPENING_BALANCE] == ["cancelled"]

    # Booked again, approved from a staged set_opening_balances.
    params = {"closed_period_id": seed.ab.closing, "next_period_id": seed.ab.next}
    operation = await stage_operation(world, company_id, "set_opening_balances", params)
    data = await as_user(lambda: approve(world, company_id, operation))
    assert (await link_counts(session, [company_id]))[str(data["opening_balance_entry_id"])] == 1
    await assert_no_voucher_gaps(session, [company_id])

  async def test_with_nothing_refused_strict_posts_every_flow_with_its_events_and_no_gap(
    self, world: World, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("strict")
    seed = await seed_all(world)
    for flow in FLOWS:
      await run_flow(seed, flow)
    counts = await link_counts(world.session, seed.companies)
    posted = [entry["id"] for company_id in seed.companies for entry in await entries_of(world.session, company_id) if entry["status"] == "posted"]
    # The verifikat the flows close on top of: four, two and one.
    assert sum(counts[entry_id] != 1 for entry_id in posted) == 7
    await assert_no_voucher_gaps(world.session, seed.companies)


# ── step 3: the cut-off's correction of a cash verifikat booked before it ────────────────────────────────────────


@dataclass(frozen=True)
class CorrectionSeed:
  world: World
  company: Company
  # E: the kontantmetod cash verifikat booked at the payment.
  cash_entry_id: str


async def seed_correction(world: World) -> CorrectionSeed:
  """An enskild firma of its own: F-20, open on 31 December 2025, paid on 14 January 2026 through a cash verifikat E
  (revenue and moms booked at payment) before the cut-off was run."""
  company = await insert_books(world, "Rättelse Firma", "enskild_firma", "cash")
  invoice_id = await insert_invoice(world, company.company_id, ("Kund AB", "swedish_business"), **unpaid_at_year_end("F-20"))
  lines: list[Line] = [("1930", 10000, 0), ("3001", 0, 8000), ("2611", 0, 2000)]
  source = {"source_type": "invoice_cash_payment", "source_id": str(invoice_id)}
  cash_entry_id = await post_setup_entry(world, company.company_id, company.next, "2026-01-14", "Kontantbetalning F-20", lines, **source)
  await insert_row(
    world.session,
    "invoice_payments",
    {
      "user_id": world.user_id,
      "company_id": company.company_id,
      "invoice_id": invoice_id,
      "payment_date": date(2026, 1, 14),
      "amount": 10000,
      "currency": "SEK",
      "journal_entry_id": UUID(cash_entry_id),
    },
  )
  return CorrectionSeed(world, company, cash_entry_id)


async def run_correction(seed: CorrectionSeed) -> tuple[dict[str, Any], list[dict[str, Any]]]:
  """The cut-off approved from a staged operation, and the verifikat it wrote."""
  session, company_id = seed.world.session, seed.company.company_id
  before = await entry_ids_of(session, company_id)

  async def stage_and_approve() -> dict[str, Any]:
    return await approve(seed.world, company_id, await stage_cutoff(seed.world, seed.company))

  data = await as_user(stage_and_approve)
  return data, await dump_entries(session, company_id, await entry_ids_of(session, company_id) - before)


class TestKontantmetodCutoffCorrectsACashVerifikat:
  async def test_books_the_same_carry_storno_and_rattelse_with_shadow_and_links_the_rattelses_two_events(
    self, world: World, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("off")
    off_seed = await seed_correction(world)
    off_data, off_entries = await run_correction(off_seed)
    assert (off_data["compensated"], off_data["correction_failed"], off_data["remaining"]) == ([], [], 0)
    assert [c["cash_entry_id"] for c in off_data["corrected"]] == [off_seed.cash_entry_id]
    assert sorted((entry["source_type"], entry["status"], entry["entry_date"]) for entry in off_entries) == [
      ("correction", "posted", "2026-01-14"),
      ("storno", "posted", "2026-01-14"),
      ("year_end", "posted", "2025-12-31"),
    ]
    assert await event_links(world.session, [off_seed.company.company_id]) == []

    posting_events("shadow")
    seed = await seed_correction(world)
    company_id = seed.company.company_id
    data, entries = await run_correction(seed)
    assert without_ids(entries) == without_ids(off_entries)

    written = {entry["source_type"]: entry["id"] for entry in entries}
    assert data["corrected"] == [
      {"cash_entry_id": seed.cash_entry_id, "storno_entry_id": written["storno"], "correction_entry_id": written["correction"]}
    ]
    links = await event_links(world.session, [company_id])
    # One event per verifikat; E, booked before, has none.
    assert sorted(link["journal_entry_id"] for link in links) == sorted(written.values())
    by_entry = {link["journal_entry_id"]: link for link in links}
    carry = by_entry[written["year_end"]]
    assert (carry["kind"], carry["role"], carry["subject_type"]) == ("year_end.closing", "produced", "fiscal_period")
    operation_id = carry["pending_operation_id"]
    assert UUID_RE.fullmatch(operation_id or "")
    today = await scalar(world.session, "SELECT (now() AT TIME ZONE 'Europe/Stockholm')::date::text")
    for source_type, kind, role in (("storno", "ledger.storno", "reversal"), ("correction", "ledger.correction", "correction")):
      event = by_entry[written[source_type]]
      fields = {
        "kind": kind,
        "role": role,
        "category": None,
        "occurred_on": today,
        "subject_type": "journal_entry",
        "subject_id": seed.cash_entry_id,
        "party_type": None,
        "currency": None,
        "amount": None,
        "tax_amounts": [],
        "jurisdiction": "SE",
        "actor_type": "user",
        "entry_status": "posted",
        "pending_operation_id": operation_id,
      }
      assert {key: event[key] for key in fields} == fields, kind
      assert event["evidence"]["link_basis"] == STAGED, kind
      assert event["evidence"]["link_evidence"] == {"pending_operation_id": operation_id}, kind
    assert by_entry[written["storno"]]["mapping_version"] is None
    assert by_entry[written["correction"]]["mapping_version"].startswith("se.kontantmetod-cutoff@")
    await assert_no_voucher_gaps(world.session, [company_id])

  @pytest.mark.parametrize("kind", ["ledger.storno", "ledger.correction"])
  async def test_under_strict_a_refused_correction_event_stops_the_correction_before_a_number_is_drawn_and_a_rerun_corrects(
    self, kind: str, world: World, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("strict")
    session = world.session
    seed = await seed_correction(world)
    company_id = seed.company.company_id
    drawn = await last_voucher_number(session, company_id)
    async with refusing(session, "event_kind", kind):
      data, entries = await run_correction(seed)
    # The carry stands, linked; both correction events come before the storno's draft, so neither refusal draws a number.
    assert (data["compensated"], data["corrected"], data["remaining"], len(data["posted"])) == ([], [], 0, 1)
    assert data["correction_failed"] == [{"cash_entry_id": seed.cash_entry_id, "code": "BOOKKEEPING_DATABASE_ERROR"}]
    assert [(entry["source_type"], entry["status"]) for entry in entries] == [("year_end", "posted")]
    assert await last_voucher_number(session, company_id) == drawn + 1
    assert {entry["id"]: entry["status"] for entry in await entries_of(session, company_id)}[seed.cash_entry_id] == "posted"
    await assert_no_voucher_gaps(session, [company_id])

    # The next run finds E still posted against a carry that stands and makes only the correction, with both events linked.
    rerun, corrected = await run_correction(seed)
    assert (rerun["posted"], rerun["compensated"], rerun["correction_failed"]) == ([], [], [])
    assert sorted((entry["source_type"], entry["status"]) for entry in corrected) == [("correction", "posted"), ("storno", "posted")]
    assert await last_voucher_number(session, company_id) == drawn + 3
    links = await event_links(session, [company_id])
    linked = {
      entry["source_type"]: [(link["kind"], link["role"]) for link in links if link["journal_entry_id"] == entry["id"]] for entry in corrected
    }
    assert linked == {"correction": [("ledger.correction", "correction")], "storno": [("ledger.storno", "reversal")]}
    await assert_no_voucher_gaps(session, [company_id])
