"""Port of tests/pg/posting-parity-opening-balances.pg.test.ts (4 cases): the posting port, step 2h. Booking output does not
change when the opening balance producers (api.sie.opening_balance.service) move onto the port.

Each flow runs through the real producer on a freshly seeded company with five open fiscal years: set_opening_balances from
the dashboard as the owner and inside a staged approval on an API key, and correct_opening_balances (one with cascade,
which carries the delta into the next year's IB; one on an API key). Every verifikat a flow writes is dumped normalised
with the years' IB pointers and each door's outcome, and compared with the committed fixture
(tests/fixtures/posting-parity-opening-balances.fixture.json), taken before these producers went through the port. With
POSTING_EVENTS=shadow the dump is the same and every verifikat has exactly one event linked; a failed event or link write
still posts under shadow and stops the posting before a voucher number is drawn under strict.

The TS's PostgREST shim has no counterpart: the doors run on the test's session. Amounts are dumped through trim_scale. One
transaction has one now(), so a flow's verifikat are named by year and number, not by the order they were created in. Until
agent.api.24 lands, the staged approval runs through the payroll parity test's stand-in for run_in_operation_commit.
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
from api.agent import commit_scope
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.journal_rpc import detect_voucher_gaps
from api.common.dates import today_iso_stockholm
from api.invoices.service import OperationOutcome
from api.settings import settings
from api.sie.opening_balance.service import correct_opening_balances, set_opening_balances
from api.tests.fixtures.pg import insert_fiscal_period, scalar, seed_company
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.salary import test_pg_posting_parity_payroll as payroll_parity
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-opening-balances.fixture.json"
YEARS = ("2025", "2026", "2027", "2028", "2029")
OWNER = CommitActor(type="user")
KEY = CommitActor(type="api_key", label="Bokföringsbyrån")
STAGED = "agent_proposed_user_approved"

type Line = tuple[str, int, int]

IB: list[Line] = [("1930", 100000, 0), ("1510", 20000, 0), ("2081", 0, 25000), ("2440", 0, 15000), ("2091", 0, 80000)]
# 1 500 kronor less in the bank and on 2440: a supplier paid before the year began.
IB_CORRECTED: list[Line] = [("1930", 98500, 0), ("1510", 20000, 0), ("2081", 0, 25000), ("2440", 0, 13500), ("2091", 0, 80000)]
IB_NEXT: list[Line] = [("1930", 130000, 0), ("2081", 0, 25000), ("2091", 0, 105000)]


@dataclass(frozen=True)
class Seed:
  """An aktiebolag with five open fiscal years and no IB in any of them."""

  session: AsyncSession
  user_id: UUID
  company_id: UUID
  periods: dict[str, UUID]

  @property
  def ctx(self) -> OperationContext:
    return OperationContext(self.session, self.company_id, self.user_id, structlog.get_logger("test"))


def _input(seed: Seed, year: str, lines: list[Line], **options: Any) -> dict[str, Any]:
  return {
    "fiscal_period_id": str(seed.periods[year]),
    "lines": [{"account_number": account, "debit_amount": debit, "credit_amount": credit} for account, debit, credit in lines],
    **options,
  }


async def set_ib(seed: Seed, year: str, lines: list[Line], *, actor: CommitActor = OWNER) -> OperationOutcome:
  """The v1 and MCP door (an API key) takes balance sheet accounts only."""
  return await run_with_actor(actor, lambda: set_opening_balances(seed.ctx, _input(seed, year, lines), balance_sheet_only=actor is KEY))


async def correct_ib(seed: Seed, year: str, lines: list[Line], *, cascade: bool | None = None, actor: CommitActor = OWNER) -> OperationOutcome:
  return await run_with_actor(actor, lambda: correct_opening_balances(seed.ctx, _input(seed, year, lines, cascade=cascade), balance_sheet_only=actor is KEY))


async def _set(seed: Seed) -> list[OperationOutcome]:
  return [await set_ib(seed, "2025", IB)]


async def _correct(seed: Seed) -> list[OperationOutcome]:
  return [await set_ib(seed, "2026", IB), await correct_ib(seed, "2026", IB_CORRECTED)]


async def _cascade(seed: Seed) -> list[OperationOutcome]:
  return [
    await set_ib(seed, "2027", IB),
    await set_ib(seed, "2028", IB_NEXT),
    await correct_ib(seed, "2027", IB_CORRECTED, cascade=True),
  ]


async def _staged_set(seed: Seed) -> list[OperationOutcome]:
  return [await commit_scope.run_in_operation_commit(str(uuid4()), lambda: set_ib(seed, "2029", IB, actor=KEY))]


async def _key_correct(seed: Seed) -> list[OperationOutcome]:
  return [await correct_ib(seed, "2029", IB_CORRECTED, cascade=False, actor=KEY)]


@dataclass(frozen=True)
class ExpectedEvent:
  """The business event shadow mode records for one verifikat, named by year and voucher number. A storno is dated today."""

  year: str
  voucher: int
  kind: Literal["ledger.opening_balance", "ledger.storno"] = "ledger.opening_balance"
  link_basis: str = "user_created"
  actor: CommitActor = OWNER


@dataclass(frozen=True)
class Flow:
  """One scripted booking through a real door, and the event of every verifikat it writes."""

  name: str
  run: Callable[[Seed], Awaitable[list[OperationOutcome]]]
  events: list[ExpectedEvent]


def corrected(year: str, **by: Any) -> list[ExpectedEvent]:
  """The corrected IB and the storno of the old one, in the numbers after it."""
  return [ExpectedEvent(year, 2, **by), ExpectedEvent(year, 3, "ledger.storno", **by)]


FLOWS = [
  Flow("set: the IB typed for a year, from the dashboard", _set, [ExpectedEvent("2025", 1)]),
  Flow("correct: a corrected IB booked, the old one stornoed, the year relinked", _correct, [ExpectedEvent("2026", 1), *corrected("2026")]),
  Flow(
    "correct with cascade: the next year IB replaced in SQL with the same delta",
    _cascade,
    # The cascade writes 2028's correction and links it itself.
    [ExpectedEvent("2027", 1), ExpectedEvent("2028", 1), *corrected("2027"), *corrected("2028")],
  ),
  Flow(
    "set inside a staged approval, from the v1 and MCP door (service role)",
    _staged_set,
    [ExpectedEvent("2029", 1, link_basis=STAGED, actor=KEY)],
  ),
  Flow(
    "correct from the v1 and MCP door (service role): the corrected IB booked and linked, the old one stornoed",
    _key_correct,
    corrected("2029", link_basis="client_asserted", actor=KEY),
  ),
]


def fixture() -> dict[str, Any]:
  """The recorded dump, its amounts trimmed as DUMP_SQL trims: the cascade's SQL wrote '1500.00' where the doors wrote '1500'."""
  recorded = json.loads(FIXTURE.read_text(encoding="utf-8"))
  for line in (line for dump in recorded["dumps"] for entry in dump["entries"] for line in entry["lines"]):
    for side in ("debit_amount", "credit_amount"):
      line[side] = f"{Decimal(line[side]).normalize():f}"
  return recorded


async def rows(session: AsyncSession, sql: str, **params: Any) -> list[dict[str, Any]]:
  return [dict(row) for row in (await session.execute(text(sql), params)).mappings()]


def outcome_of(outcome: OperationOutcome) -> dict[str, Any]:
  """What a door answered, without ids."""
  if not outcome.ok:
    return {"ok": False, "code": outcome.code}
  data = outcome.data
  answer = {"ok": True, "voucher": f"{data['voucher_series']}{data['voucher_number']}"}
  answer |= {key: data[key] for key in ("lines_created", "total_debit", "total_credit")}
  if cascade := data.get("cascade"):
    answer["cascade"] = {
      "corrected": [period["period_name"] for period in cascade["corrected"]],
      "skipped": [[period["period_name"], period["reason"]] for period in cascade["skipped"]],
      "failed": cascade.get("failed", False),
    }
  return answer


# The verifikat a flow wrote, normalised: no ids, no timestamps. Lines are compared as a set, in account, amount and text
# order, without sort_order: the lines the service hands the engine, in order, are pinned by test_opening_balance_engine_input.py.
DUMP_SQL = """
  SELECT je.id::text AS id, fp.name AS year, je.voucher_series, je.voucher_number, je.entry_date::text AS entry_date, je.description,
         je.source_type, je.status, je.notes, r.voucher_number AS reverses_voucher,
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
                    'sort_order', NULL)
                  ORDER BY l.account_number, l.debit_amount, l.credit_amount, l.line_description, l.dimensions::text)
             FROM journal_entry_lines l
            WHERE l.journal_entry_id = je.id
         ), '[]'::jsonb) AS lines
    FROM journal_entries je
    JOIN fiscal_periods fp ON fp.id = je.fiscal_period_id
    LEFT JOIN journal_entries r ON r.id = je.reverses_id
   WHERE je.company_id = :c AND NOT je.id = ANY(CAST(:before AS uuid[]))
   ORDER BY je.voucher_series, je.voucher_number, je.entry_date, fp.period_start
"""


@dataclass(frozen=True)
class FlowRun:
  seed: Seed
  recorded: dict[str, Any]
  # Per flow: the verifikat it wrote, by year and voucher number.
  posted: list[dict[tuple[str, int], str]]


async def seed_all(session: AsyncSession) -> Seed:
  s = await seed_company(session)
  periods = {"2026": s.fiscal_period_id}
  for year in YEARS:
    if year not in periods:
      start, end = date(int(year), 1, 1), date(int(year), 12, 31)
      periods[year] = await insert_fiscal_period(session, s.user_id, s.company_id, name=year, period_start=start, period_end=end)
  return Seed(session, s.user_id, s.company_id, periods)


async def run_flows(session: AsyncSession) -> FlowRun:
  seed = await seed_all(session)
  dumps: list[dict[str, Any]] = []
  posted: list[dict[tuple[str, int], str]] = []
  written: list[str] = []
  for flow in FLOWS:
    outcomes = [outcome_of(outcome) for outcome in await flow.run(seed)]
    entries = await rows(session, DUMP_SQL, c=seed.company_id, before=written)
    posted.append({(entry.pop("year"), entry["voucher_number"]): entry.pop("id") for entry in entries})
    assert len(posted[-1]) == len(entries), flow.name
    written += posted[-1].values()
    dumps.append({"flow": flow.name, "outcomes": outcomes, "entries": entries})
  # Each year's IB pointer as the doors leave it.
  register = await rows(
    session,
    """
    SELECT fp.name, fp.opening_balances_set, je.voucher_series AS ib_series, je.voucher_number AS ib_voucher, je.status AS ib_status
      FROM fiscal_periods fp LEFT JOIN journal_entries je ON je.id = fp.opening_balance_entry_id
     WHERE fp.company_id = :c ORDER BY fp.period_start
    """,
    c=seed.company_id,
  )
  return FlowRun(seed, {"dumps": dumps, "register": register}, posted)


async def event_links(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """Every event of the company, once per link."""
  return await rows(
    session,
    """
    SELECT e.id::text AS id, e.kind, e.category, e.occurred_on::text AS occurred_on, e.subject_type, e.subject_id::text AS subject_id,
           e.party_type, e.party_id::text AS party_id, e.currency, e.amount, e.amount_sek, e.tax_amounts, e.evidence,
           e.pending_operation_id::text AS pending_operation_id, e.actor_type, e.actor_label, e.mapping_version, e.jurisdiction,
           e.idempotency_key, l.role, l.journal_entry_id::text AS journal_entry_id
      FROM business_events e LEFT JOIN business_event_entries l ON l.business_event_id = e.id
     WHERE e.company_id = :c
    """,
    c=company_id,
  )


async def link_counts(session: AsyncSession, company_id: UUID) -> dict[str, int]:
  """Every verifikat of the company with how many event links it has."""
  found = await rows(
    session,
    """
    SELECT je.id::text AS id, (SELECT count(*) FROM business_event_entries l WHERE l.journal_entry_id = je.id) AS links
      FROM journal_entries je WHERE je.company_id = :c
    """,
    c=company_id,
  )
  return {row["id"]: row["links"] for row in found}


async def last_voucher_number(session: AsyncSession, company_id: UUID) -> int:
  """How many voucher numbers the company has drawn, over every year and series."""
  return await scalar(session, "SELECT coalesce(sum(last_number), 0)::int FROM voucher_sequences WHERE company_id = :c", c=company_id)


async def year_ib(seed: Seed, year: str) -> dict[str, Any]:
  """How many IB verifikat the year has posted, and the one its pointer names."""
  [found] = await rows(
    seed.session,
    """
    SELECT (SELECT count(*) FROM journal_entries je
             WHERE je.fiscal_period_id = fp.id AND je.source_type = 'opening_balance' AND je.status = 'posted') AS posted,
           fp.opening_balance_entry_id AS pointer, fp.opening_balances_set AS is_set
      FROM fiscal_periods fp WHERE fp.id = :p
    """,
    p=seed.periods[year],
  )
  return found


async def expect_no_voucher_gaps(seed: Seed) -> None:
  for year in YEARS:
    assert await detect_voucher_gaps(seed.session, seed.company_id, seed.periods[year], "A") == [], year


type EventTable = Literal["business_events", "business_event_entries"]


async def fail_inserts(session: AsyncSession, table: EventTable, only_for: str | None = None) -> Callable[[], Awaitable[None]]:
  """A trigger that refuses every insert into `table`, or only a link to a verifikat whose description is exactly `only_for`."""
  fn = f"pg_test_ob_fail_{table}"
  condition = f"EXISTS (SELECT 1 FROM journal_entries je WHERE je.id = NEW.journal_entry_id AND je.description = '{only_for}')" if only_for else "true"
  await session.execute(
    text(f"""
      CREATE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN
        IF {condition} THEN RAISE EXCEPTION 'pg-test: % refused', TG_TABLE_NAME; END IF;
        RETURN NEW;
      END; $$
    """)
  )
  await session.execute(text(f"CREATE TRIGGER {fn} BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION {fn}()"))

  async def restore() -> None:
    await session.execute(text(f"DROP TRIGGER {fn} ON {table}"))
    await session.execute(text(f"DROP FUNCTION {fn}()"))

  return restore


@pytest.fixture(autouse=True)
def _commit_scope(monkeypatch: pytest.MonkeyPatch) -> None:
  if payroll_parity._is_stub(commit_scope.run_in_operation_commit):
    monkeypatch.setattr(commit_scope, "committing_operation_id", payroll_parity._committing.get)
  fake_if_stubbed(monkeypatch, commit_scope, "run_in_operation_commit", payroll_parity.run_in_operation_commit)


@pytest.fixture
def posting_events(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
  """vi.stubEnv('POSTING_EVENTS', mode)."""
  return lambda mode: monkeypatch.setattr(settings, "POSTING_EVENTS", mode)


class TestPostingParityOpeningBalances:
  async def test_books_the_flows_exactly_as_before_the_move_with_posting_events_off(self, session: AsyncSession, posting_events: Callable[[str], None]) -> None:
    posting_events("off")
    assert (await run_flows(session)).recorded == fixture()

  async def test_off_writes_no_business_event(self, session: AsyncSession, posting_events: Callable[[str], None]) -> None:
    posting_events("off")
    company_id = (await run_flows(session)).seed.company_id
    assert await event_links(session, company_id) == []
    assert not any((await link_counts(session, company_id)).values())

  async def test_books_the_same_verifikat_with_shadow_and_links_one_event_to_every_ib_and_every_storno(
    self, session: AsyncSession, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("off")
    off = await run_flows(session)
    posting_events("shadow")
    shadow = await run_flows(session)
    assert shadow.recorded == off.recorded
    assert shadow.recorded == fixture()

    # Every verifikat has exactly one link, the cascade's included, and no event stands alone or has two.
    links = await event_links(session, shadow.seed.company_id)
    assert set((await link_counts(session, shadow.seed.company_id)).values()) == {1}
    assert len({link["id"] for link in links}) == len(links) == sum(len(flow.events) for flow in FLOWS)
    by_entry = {link["journal_entry_id"]: link for link in links}
    today = today_iso_stockholm()
    operations: list[str] = []
    for flow, posted in zip(FLOWS, shadow.posted, strict=True):
      assert set(posted) == {(expected.year, expected.voucher) for expected in flow.events}, flow.name
      for expected in flow.events:
        event = by_entry[posted[expected.year, expected.voucher]]
        storno = expected.kind == "ledger.storno"
        operation = event["pending_operation_id"]
        evidence: dict[str, Any] = {"link_basis": expected.link_basis}
        if expected.link_basis == STAGED:
          operations.append(operation)
          evidence["link_evidence"] = {"pending_operation_id": operation}
        else:
          assert operation is None, flow.name
        assert {k: v for k, v in event.items() if k not in ("id", "journal_entry_id", "pending_operation_id")} == {
          "kind": expected.kind,
          "role": "reversal" if storno else "produced",
          "category": None,
          "occurred_on": today if storno else f"{expected.year}-01-01",
          "subject_type": "fiscal_period",
          "subject_id": str(shadow.seed.periods[expected.year]),
          "party_type": None,
          "party_id": None,
          "currency": None,
          "amount": None,
          "amount_sek": None,
          "tax_amounts": [],
          "evidence": evidence,
          "actor_type": expected.actor.type,
          "actor_label": expected.actor.label,
          "mapping_version": None,
          "jurisdiction": "SE",
          "idempotency_key": None,
        }, f"{flow.name}: {expected}"
    [operation] = operations
    assert UUID(operation)

  async def test_shadow_posts_through_a_failed_event_or_link_write_and_strict_stops_before_a_voucher_number_is_drawn(
    self, session: AsyncSession, posting_events: Callable[[str], None]
  ) -> None:
    seed = await seed_all(session)
    company_id = seed.company_id

    # A year of its own per table, and one without an IB for strict's set.
    cases: list[tuple[EventTable, str, str]] = [("business_events", "2025", "2027"), ("business_event_entries", "2026", "2028")]
    for table, year, empty in cases:
      restore = await fail_inserts(session, table)

      # Shadow: the IB, its correction and the storno post, without an event (or a link).
      posting_events("shadow")
      before = await last_voucher_number(session, company_id)
      assert outcome_of(await set_ib(seed, year, IB))["ok"]
      assert outcome_of(await correct_ib(seed, year, IB_CORRECTED))["ok"]
      assert await last_voucher_number(session, company_id) == before + 3
      assert not any((await link_counts(session, company_id)).values())

      # Strict: a correction stops before the corrected IB's number and the year keeps its IB; a set stops the same way.
      posting_events("strict")
      drawn = await last_voucher_number(session, company_id)
      ib_before = await year_ib(seed, year)
      assert outcome_of(await correct_ib(seed, year, IB)) == {"ok": False, "code": "OB_CORRECT_FAILED"}
      assert await year_ib(seed, year) == ib_before
      assert outcome_of(await set_ib(seed, empty, IB)) == {"ok": False, "code": "OB_EXECUTE_FAILED"}
      assert await year_ib(seed, empty) == {"posted": 0, "pointer": None, "is_set": False}
      assert await last_voucher_number(session, company_id) == drawn
      await restore()

    # Strict, with only the link to the old IB's storno refused: the corrected IB posts and the year is relinked to it, the
    # storno stops before its number, the year is pointed back at its old IB and the corrected IB is stornoed again. Two
    # numbers drawn, no gap.
    assert outcome_of(await set_ib(seed, "2029", IB))["ok"]
    ib_before = await year_ib(seed, "2029")
    restore = await fail_inserts(session, "business_event_entries", "Makulering: Ingående balanser")
    drawn = await last_voucher_number(session, company_id)
    assert outcome_of(await correct_ib(seed, "2029", IB_CORRECTED)) == {"ok": False, "code": "OB_CORRECT_FAILED"}
    assert await last_voucher_number(session, company_id) == drawn + 2
    assert await year_ib(seed, "2029") == ib_before
    await restore()

    # With nothing refused, strict corrects the year, both of its verifikat linked.
    assert outcome_of(await correct_ib(seed, "2029", IB_CORRECTED))["ok"]
    counts = await link_counts(session, company_id)
    entries = await rows(
      session, "SELECT id::text AS id FROM journal_entries WHERE fiscal_period_id = :p ORDER BY voucher_number DESC LIMIT 2", p=seed.periods["2029"]
    )
    assert [counts[entry["id"]] for entry in entries] == [1, 1]
    await expect_no_voucher_gaps(seed)
