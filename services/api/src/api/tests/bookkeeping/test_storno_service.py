"""Port of src/lib/core/bookkeeping/__tests__/storno-service.test.ts (85 cases; the it.each over the registers is two tests) against
api.bookkeeping.storno_service.correct_entry, on real rows.

The TS fed correctEntry a queued supabase mock (one result per query, in order) and mocked the engine and the
correction's helper modules (storno-target, own-correction-flow, correction-bank-leg, correction-payment-relink,
vat-revenue-accounts, period-service). Here the original, its chart, periods and registers are real rows and the whole
flow writes through the real engine; a TS step that "fails" is the engine function storno_service calls for that step,
replaced to fail the same way (insert_correction_entry_header, insert_entry_lines, mark_entry_reversed), or a temporary
trigger that raises the TS's message (the DDL rolls back with the test). cancel_orphaned_entry runs for real, wrapped to
record its calls; where the TS mocked a refusal, the wrapper returns that refusal. "No number drawn" is read off the
voucher counters. Other modules' stubs (dimensions, documents' relink, account backfill) run as engine_fakes while they
are PortStubs.

The cases marked HEAD wait for storno-service.ts at the pin (bookkeeping.delta.28), which brings the storno target, the
register, bank account and importmoms checks, the carried note, the currency rules, sides_swapped,
in_first_open_period_when_locked and keep_learned_templates.
"""

import importlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from api.accounts import account_backfill
from api.bookkeeping import engine, storno_service, storno_target
from api.bookkeeping.journal_rpc import commit_journal_entry
from api.bookkeeping.service import (
  BookkeepingDatabaseError,
  CorrectionBankAccountChangedError,
  CorrectionChainTooDeepError,
  EntryAlreadyReversedError,
  ImportVatWithoutBaseError,
  MeaninglessCorrectionError,
  OpeningBalanceCorrectionOwnFlowError,
  SalaryRunCorrectionOwnFlowError,
  TargetPeriodClosedError,
  TargetPeriodLockedError,
)
from api.events.bus import event_bus
from api.reports import vat_revenue_accounts
from api.tests.bookkeeping.conftest import insert_period
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs, insert_accounts
from api.tests.bookkeeping.journal_fixtures import entry
from api.tests.bookkeeping.test_customer_invoice_underlag import insert_invoice, insert_payment
from api.tests.bookkeeping.test_storno_service_engine_input import Recorder
from api.tests.fixtures.pg import Line, Seeded, insert_cash_account, insert_document, insert_draft_journal_entry, insert_transaction, scalar, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import event as sa_event
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

HEAD = behind_pin("files", "src/lib/core/bookkeeping/storno-service.ts", "correctEntry at the pin (bookkeeping.delta.28)")
# The head signature, untyped: the port at the previous pin takes none of the head's keyword arguments.
correct_entry: Any = storno_service.correct_entry

CORRECTED_LINES = [
  {"account_number": "5420", "debit_amount": 1200, "credit_amount": 0},
  {"account_number": "1930", "debit_amount": 0, "credit_amount": 1200},
]
ORIGINAL_LINES = (Line("5410", debit_amount=1000), Line("1930", credit_amount=1000))


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


async def seeded(session: AsyncSession, *extra: str) -> Seeded:
  s = await seed_company(session)
  await insert_accounts(session, s.company_id, s.user_id, *dict.fromkeys(("1930", "4010", "5410", "5420", "5430", *extra)))
  return s


async def original_entry(session: AsyncSession, s: Seeded, **kwargs: Any) -> str:
  kwargs.setdefault("lines", ORIGINAL_LINES)
  kwargs.setdefault("description", "Test purchase")
  kwargs.setdefault("entry_date", "2026-06-15")
  return str(await entry(session, s, number=kwargs.pop("number", 1), **kwargs))


async def rows(session: AsyncSession, s: Seeded) -> list[dict[str, Any]]:
  """Every journal entry of the company in insert order (what the TS read off its `inserts` log)."""
  result = await session.execute(
    text("""
      SELECT id::text, source_type, status, entry_date::text, fiscal_period_id::text, description, voucher_number,
             reverses_id::text, correction_of_id::text, reversed_by_id::text
        FROM journal_entries WHERE company_id = :c ORDER BY created_at, voucher_number
    """),
    {"c": s.company_id},
  )
  return [dict(r) for r in result.mappings()]


async def written(session: AsyncSession, s: Seeded) -> list[dict[str, Any]]:
  """The storno/rättelse pair a correction wrote, storno first (created_at ties inside the test transaction)."""
  return sorted((r for r in await rows(session, s) if r["source_type"] in ("storno", "correction")), key=lambda r: r["source_type"] != "storno")


async def line_bags(session: AsyncSession, entry_id: str) -> list[tuple[str, dict[str, str]]]:
  result = await session.execute(
    text("SELECT account_number, dimensions FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid) ORDER BY sort_order"), {"e": entry_id}
  )
  return [(r[0], r[1]) for r in result]


@dataclass
class CancelSpy:
  calls: list[str] = field(default_factory=list)
  refusal: dict[str, Any] | None = None


def spy_cancel(monkeypatch: pytest.MonkeyPatch, refusal: dict[str, Any] | None = None) -> CancelSpy:
  """engine.cancel_orphaned_entry, recorded; with `refusal`, refused as the TS's mockResolvedValue({ error })."""
  spy = CancelSpy(refusal=refusal)
  real = engine.cancel_orphaned_entry

  async def wrapped(session: AsyncSession, company_id: Any, user_id: Any, entry_id: str, **kwargs: Any) -> dict[str, Any] | None:
    spy.calls.append(str(entry_id))
    if spy.refusal is not None:
      return spy.refusal
    return await real(session, company_id, user_id, entry_id, **kwargs)

  monkeypatch.setattr(engine, "cancel_orphaned_entry", wrapped)
  return spy


def fail_mark_reversed(monkeypatch: pytest.MonkeyPatch, *, lands: bool = False) -> None:
  """The CAS that marks the original reversed reports failure. With `lands`, the UPDATE did commit (the ambiguous
  error the TS modelled as `{ error: 'fetch failed' }` followed by a re-read that shows the link)."""
  real = engine.mark_entry_reversed

  async def failing(session: AsyncSession, entry_id: str, reversal_id: str) -> bool:
    if lands:
      assert await real(session, entry_id, reversal_id)
    return False

  monkeypatch.setattr(engine, "mark_entry_reversed", failing)


def fail_header(monkeypatch: pytest.MonkeyPatch, source_type: str) -> None:
  real = engine.insert_correction_entry_header

  async def failing(session: AsyncSession, values: dict[str, Any]) -> str:
    if values["source_type"] == source_type:
      raise DBAPIError("INSERT", {}, Exception("DB error"))
    return await real(session, values)

  monkeypatch.setattr(engine, "insert_correction_entry_header", failing)


async def raise_on_update(session: AsyncSession, table: str, message: str) -> None:
  """A trigger refusing an UPDATE of `table` that moves a row's journal_entry_id with `message` (rolled back with the
  test). Row-level, so the other writes the flow makes to the table (none move journal_entry_id) go through."""
  await session.execute(
    text(f"""
      CREATE OR REPLACE FUNCTION pg_temp.refuse_{table}() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN RAISE EXCEPTION '{message}'; END $$
    """)
  )
  await session.execute(
    text(
      f"CREATE TRIGGER refuse_{table} BEFORE UPDATE ON {table} FOR EACH ROW"
      + f" WHEN (OLD.journal_entry_id IS DISTINCT FROM NEW.journal_entry_id) EXECUTE FUNCTION pg_temp.refuse_{table}()"
    )
  )


async def status_of(session: AsyncSession, entry_id: str) -> str:
  return await scalar(session, "SELECT status FROM journal_entries WHERE id = CAST(:id AS uuid)", id=entry_id)


async def books(session: AsyncSession, s: Seeded) -> tuple[Any, ...]:
  """The company's verifikat, its line count and its voucher counters: unchanged when nothing was written and no number
  was drawn."""
  lines = await scalar(
    session, "SELECT count(*) FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id WHERE e.company_id = :c", c=s.company_id
  )
  counters = await session.execute(
    text("SELECT fiscal_period_id::text, voucher_series, last_number FROM voucher_sequences WHERE company_id = :c ORDER BY 1, 2"), {"c": s.company_id}
  )
  return await rows(session, s), lines, [tuple(r) for r in counters]


async def refused_untouched(session: AsyncSession, s: Seeded, orig: str, lines: list[dict[str, Any]], **options: Any) -> Any:
  """correct_entry refuses before anything is written; returns the refusal."""
  before = await books(session, s)
  with pytest.raises(Exception) as err:
    await correct_entry(session, s.company_id, s.user_id, orig, lines, **options)
  assert await books(session, s) == before
  return err.value


def meaningless(refusal: Any) -> tuple[str, str]:
  assert isinstance(refusal, MeaninglessCorrectionError)
  return refusal.code, cast(Any, refusal).reason


def head_module(name: str) -> Any:
  """A module storno-service.ts imports at the pin, not ported yet."""
  return importlib.import_module(f"api.bookkeeping.{name}")


def replace_everywhere(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, function: Any) -> None:
  """`module.name` replaced there and where storno_service imported it by name."""
  monkeypatch.setattr(module, name, function)
  if hasattr(storno_service, name):
    monkeypatch.setattr(storno_service, name, function)


def debit(account: str, amount: float, **facts: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": amount, "credit_amount": 0, **facts}


def credit(account: str, amount: float, **facts: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": 0, "credit_amount": amount, **facts}


async def foreign_original(session: AsyncSession, s: Seeded, *lines: dict[str, Any]) -> str:
  """A posted original whose lines carry currency facts (Kundbetalning, A1)."""
  entry_id = await insert_draft_journal_entry(session, s, entry_date=date(2026, 6, 15), description="Kundbetalning")
  for index, line in enumerate(lines):
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, currency, amount_in_currency, exchange_rate, sort_order)
        VALUES (:je, :account_number, :debit_amount, :credit_amount, :currency, :amount_in_currency, :exchange_rate, :index)
      """),
      {"currency": "SEK", "amount_in_currency": None, "exchange_rate": None, **line, "je": entry_id, "index": index},
    )
  await commit_journal_entry(session, s.company_id, entry_id)
  return str(entry_id)


async def stored_lines(session: AsyncSession, entry_id: str, *columns: str) -> list[tuple[Any, ...]]:
  """The entry's lines, numerics as floats."""
  result = await session.execute(
    text(f"SELECT {', '.join(columns)} FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid) ORDER BY sort_order"), {"e": entry_id}
  )
  return [tuple(v if v is None or isinstance(v, str) else float(v) for v in r) for r in result]


@contextmanager
def heard(*names: str) -> Iterator[list[tuple[str, Any]]]:
  """The events of these names, in the order they were emitted."""
  seen: list[tuple[str, Any]] = []

  def listener(name: str) -> Any:
    async def handler(payload: Any, _session: Any = None) -> None:
      seen.append((name, getattr(payload, "payload", payload)))

    return handler

  unsubscribes = [event_bus.on(name, listener(name)) for name in names]  # type: ignore[call-overload]
  try:
    yield seen
  finally:
    for unsubscribe in unsubscribes:
      unsubscribe()


def spy_release(monkeypatch: pytest.MonkeyPatch) -> list[str]:
  """The entries engine.release_bank_rows_of_reversed_entry (run for real) was asked to release."""
  released: list[str] = []
  real = engine.release_bank_rows_of_reversed_entry

  async def wrapped(session: AsyncSession, company: Any, entry_id: str) -> None:
    released.append(str(entry_id))
    await real(session, company, entry_id)

  replace_everywhere(monkeypatch, engine, "release_bank_rows_of_reversed_entry", wrapped)
  return released


class TestCorrectEntry:
  @HEAD
  async def test_posts_the_storno_and_then_the_rattelse_through_the_commit_rpc_as_unnumbered_drafts(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """WHO on the two new verifikat: commit_journal_entry draws the number and stamps the acting user, key, OAuth client
    or cron job, instead of a status update that left committed_actor_* NULL."""
    s = await seeded(session)
    orig = await original_entry(session, s)
    drafts: list[tuple[str, dict[str, Any]]] = []
    real = engine.commit_storno_or_correction_draft

    async def recorded(session: AsyncSession, company_id: Any, entry_id: str) -> Any:
      assert company_id == s.company_id
      row = await session.execute(
        text("SELECT source_type, status, voucher_number, committed_actor_type, commit_method FROM journal_entries WHERE id = CAST(:id AS uuid)"),
        {"id": entry_id},
      )
      drafts.append((str(entry_id), dict(row.mappings().one())))
      return await real(session, company_id, entry_id)

    replace_everywhere(monkeypatch, engine, "commit_storno_or_correction_draft", recorded)
    result = await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    # The stamp is the commit's own: nothing about the original's commit is written onto the new headers.
    draft = {"status": "draft", "voucher_number": 0, "committed_actor_type": None, "commit_method": None}
    assert drafts == [
      (result["reversal"]["id"], {"source_type": "storno", **draft}),
      (result["corrected"]["id"], {"source_type": "correction", **draft}),
    ]

  async def test_cancels_the_storno_and_posts_no_rattelse_when_the_commit_rpc_refuses_the_storno(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s)
    await session.execute(
      text("CREATE FUNCTION pg_temp.refuse_post() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'balance trigger refused'; END $$")
    )
    await session.execute(
      text("CREATE TRIGGER refuse_post BEFORE UPDATE ON journal_entries FOR EACH ROW WHEN (NEW.status = 'posted') EXECUTE FUNCTION pg_temp.refuse_post()")
    )
    cancel = spy_cancel(monkeypatch)
    with pytest.raises(BookkeepingDatabaseError, match="balance trigger refused"):
      await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    (reversal,) = await written(session, s)
    assert (reversal["source_type"], reversal["status"]) == ("storno", "cancelled")
    assert cancel.calls == [reversal["id"]]

  async def test_creates_reversal_with_swapped_debit_credit_lines(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s)
    result = await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    assert result["reversal"] is not None
    assert result["reversal"]["reverses_id"] == orig
    assert [(ln["account_number"], ln["debit_amount"], ln["credit_amount"]) for ln in result["reversal"]["lines"]] == [("5410", 0, 1000), ("1930", 1000, 0)]

  async def test_links_original_reversal_corrected_via_ids(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s)
    result = await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    reversal, corrected = result["reversal"], result["corrected"]
    assert corrected["correction_of_id"] == orig
    entries = {r["id"]: r for r in await rows(session, s)}
    assert (entries[orig]["status"], entries[orig]["reversed_by_id"]) == ("reversed", reversal["id"])
    assert entries[reversal["id"]]["reverses_id"] == orig

  async def test_validates_balance_of_corrected_lines_rejects_unbalanced(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s)
    with pytest.raises(Exception, match="not balanced"):
      await correct_entry(
        session,
        s.company_id,
        s.user_id,
        orig,
        [{"account_number": "5420", "debit_amount": 1200, "credit_amount": 0}, {"account_number": "1930", "debit_amount": 0, "credit_amount": 1000}],
      )
    assert await written(session, s) == []

  async def test_cancels_both_entries_on_concurrent_reversal_cas_guard(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s)
    fail_mark_reversed(monkeypatch)
    cancel = spy_cancel(monkeypatch)
    with pytest.raises(Exception, match="already reversed"):
      await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    reversal, corrected = await written(session, s)
    # Both posted orphans go through the gated cleanup door, the storno first.
    assert cancel.calls == [reversal["id"], corrected["id"]]
    assert (reversal["status"], corrected["status"]) == ("cancelled", "cancelled")

  async def test_treats_an_ambiguous_cas_error_that_did_land_as_a_completed_correction(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s)
    fail_mark_reversed(monkeypatch, lands=True)
    # The cleanup door refuses the reversal: the original references it.
    cancel = spy_cancel(monkeypatch)
    result = await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    reversal, corrected = await written(session, s)
    assert (result["reversal"]["id"], result["corrected"]["id"]) == (reversal["id"], corrected["id"])
    # Only the reversal cleanup was attempted; the replacement was never cancelled.
    assert cancel.calls == [reversal["id"]]
    assert (reversal["status"], corrected["status"]) == ("posted", "posted")

  async def test_keeps_the_replacement_posted_when_the_reversal_cleanup_fails_after_a_lost_cas(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s)
    fail_mark_reversed(monkeypatch)
    cancel = spy_cancel(monkeypatch, {"message": "fetch failed"})
    with pytest.raises(Exception, match="already reversed"):
      await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    reversal, corrected = await written(session, s)
    # Cancelling the replacement while the reversal survives would net the original to zero with nothing in its place.
    assert cancel.calls == [reversal["id"]]
    assert corrected["status"] == "posted"

  async def test_keeps_the_original_error_when_the_rollback_itself_is_refused(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s)
    fail_header(monkeypatch, "correction")
    cancel = spy_cancel(monkeypatch, {"message": "was not posted within the last 15 minutes", "code": "55000"})
    with pytest.raises(BookkeepingDatabaseError):
      await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    (reversal,) = await written(session, s)
    assert cancel.calls == [reversal["id"]]

  async def test_cancels_reversal_when_corrected_entry_creation_fails(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s)
    fail_header(monkeypatch, "correction")
    cancel = spy_cancel(monkeypatch)
    with pytest.raises(BookkeepingDatabaseError):
      await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    (reversal,) = await written(session, s)
    assert cancel.calls == [reversal["id"]]
    assert reversal["status"] == "cancelled"
    assert await status_of(session, orig) == "posted"

  async def test_cancels_reversal_entry_when_reversal_lines_fail(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s)
    real = engine.insert_entry_lines
    seen: list[str] = []

    async def failing(session: AsyncSession, entry_id: str, values: list[dict[str, Any]]) -> DBAPIError | None:
      seen.append(entry_id)
      if len(seen) == 1:
        return DBAPIError("INSERT", {}, Exception("line error"))
      return await real(session, entry_id, values)

    monkeypatch.setattr(engine, "insert_entry_lines", failing)
    cancel = spy_cancel(monkeypatch)
    with pytest.raises(BookkeepingDatabaseError):
      await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    (reversal,) = await written(session, s)
    assert cancel.calls == [reversal["id"]] == seen

  async def test_mirrors_original_entry_date_on_storno_and_corrected_entries(self, session: AsyncSession) -> None:
    """Rättelsen stannar i ursprungsperioden."""
    s = await seeded(session)
    orig = await original_entry(session, s)
    await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    entries = await written(session, s)
    assert [(e["source_type"], e["entry_date"]) for e in entries] == [("storno", "2026-06-15"), ("correction", "2026-06-15")]

  async def test_rejects_rattelse_where_every_account_nets_to_zero_1930_to_1930(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s)
    reads: list[str] = []
    real = engine.entry_with_lines

    async def spy(session: AsyncSession, entry_id: str) -> Any:
      reads.append(entry_id)
      return await real(session, entry_id)

    monkeypatch.setattr(engine, "entry_with_lines", spy)
    no_op = [{"account_number": "1930", "debit_amount": 100, "credit_amount": 0}, {"account_number": "1930", "debit_amount": 0, "credit_amount": 100}]
    with pytest.raises(MeaninglessCorrectionError):
      await correct_entry(session, s.company_id, s.user_id, orig, no_op)
    # The guard runs before any DB call: the original is never fetched.
    assert reads == []

  async def test_rejects_rattelse_where_multiple_accounts_each_net_to_zero(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s)
    no_op = [
      {"account_number": "1930", "debit_amount": 100, "credit_amount": 0},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 100},
      {"account_number": "5410", "debit_amount": 50, "credit_amount": 0},
      {"account_number": "5410", "debit_amount": 0, "credit_amount": 50},
    ]
    with pytest.raises(MeaninglessCorrectionError) as err:
      await correct_entry(session, s.company_id, s.user_id, orig, no_op)
    assert (err.value.code, err.value.reason) == ("MEANINGLESS_CORRECTION", "net_zero_per_account")  # type: ignore[attr-defined]

  async def test_rejects_rattelse_identical_to_the_original_entry(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s)
    identical = [{"account_number": "5410", "debit_amount": 1000, "credit_amount": 0}, {"account_number": "1930", "debit_amount": 0, "credit_amount": 1000}]
    with pytest.raises(MeaninglessCorrectionError) as err:
      await correct_entry(session, s.company_id, s.user_id, orig, identical)
    assert (err.value.code, err.value.reason) == ("MEANINGLESS_CORRECTION", "identical_to_original")  # type: ignore[attr-defined]

  async def test_allows_rattelse_that_shifts_amounts_between_different_accounts(self, session: AsyncSession) -> None:
    # 5420 +1200, 5410 0 since absent, 1930 -1200: non-zero per account and different from the original.
    s = await seeded(session)
    orig = await original_entry(session, s)
    result = await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    assert result["corrected"] is not None

  async def test_uses_a_caller_supplied_description_for_the_corrected_entry_issue_1031(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s)
    await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES, description="Rättelse: Skulder till närstående personer, kortfristig del")
    entries = await written(session, s)
    assert len(entries) == 2
    assert (entries[1]["source_type"], entries[1]["description"]) == ("correction", "Rättelse: Skulder till närstående personer, kortfristig del")

  async def test_falls_back_to_rattelse_original_when_no_description_is_supplied(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s)
    await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    corrected = (await written(session, s))[1]
    assert (corrected["source_type"], corrected["description"]) == ("correction", "Rättelse: Test purchase")

  async def test_falls_back_to_the_auto_text_when_the_supplied_description_is_blank(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s)
    await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES, description="   ")
    assert (await written(session, s))[1]["description"] == "Rättelse: Test purchase"

  async def test_accepts_a_source_type_correction_entry_as_the_original_chained_correction(self, session: AsyncSession) -> None:
    """BFL 5 kap. 5 §: correcting C (the correction of A) only needs C to be posted, whatever its source_type."""
    s = await seeded(session)
    orig = await original_entry(session, s)
    first = await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    correction_1 = first["corrected"]["id"]
    result = await correct_entry(
      session,
      s.company_id,
      s.user_id,
      correction_1,
      [{"account_number": "5430", "debit_amount": 1500, "credit_amount": 0}, {"account_number": "1930", "debit_amount": 0, "credit_amount": 1500}],
    )
    assert result["reversal"]["reverses_id"] == correction_1
    assert result["corrected"]["correction_of_id"] == correction_1
    assert result["corrected"]["source_type"] == "correction"

  async def _chain_of_three(self, session: AsyncSession, s: Seeded) -> str:
    """orig ← c1 ← c2 ← c3, each a real rättelse: returns c3 (depth 3)."""
    target = await original_entry(session, s)
    for amount in (1100, 1200, 1300):
      lines = [{"account_number": "5420", "debit_amount": amount, "credit_amount": 0}, {"account_number": "1930", "debit_amount": 0, "credit_amount": amount}]
      target = (await correct_entry(session, s.company_id, s.user_id, target, lines))["corrected"]["id"]
    return target

  async def test_rejects_a_correction_whose_target_already_sits_3_links_deep_in_the_chain(self, session: AsyncSession) -> None:
    # Christoffer case 2026-08-11: agents stacked rättelser 10 deep.
    s = await seeded(session)
    c3 = await self._chain_of_three(session, s)
    # The guard fires before any write or voucher-number draw.
    refusal = await refused_untouched(session, s, c3, CORRECTED_LINES)
    assert isinstance(refusal, CorrectionChainTooDeepError)
    assert (refusal.code, cast(Any, refusal).depth, cast(Any, refusal).chainRootVoucher) == ("CORRECTION_CHAIN_TOO_DEEP", 3, "A1")

  async def test_allow_deep_chain_bypasses_the_chain_depth_guard_without_walking_the_chain(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seeded(session)
    c3 = await self._chain_of_three(session, s)
    walks: list[Any] = []
    real = storno_service.correction_chain_depth

    async def spy(*args: Any) -> Any:
      walks.append(args)
      return await real(*args)

    monkeypatch.setattr(storno_service, "correction_chain_depth", spy)
    result = await correct_entry(session, s.company_id, s.user_id, c3, CORRECTED_LINES, allow_deep_chain=True)
    assert result["corrected"]["correction_of_id"] == c3
    assert walks == []

  async def test_fails_fast_on_unknown_accounts_before_the_storno_exists_or_a_voucher_number_is_consumed(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Regression: the old flow created and posted the storno first, then hit AccountsNotInChartError on the corrected
    # lines and cancelled the storno again, leaving a voided 0 kr storno in the chain and burning voucher numbers.
    s = await seed_company(session)
    await insert_accounts(session, s.company_id, s.user_id, "1930", "5410")
    orig = await original_entry(session, s)
    monkeypatch.setattr(account_backfill, "backfill_standard_bas_accounts", _backfill_returning([]))
    # Nothing is written to the journal and no voucher number is drawn.
    refusal = await refused_untouched(session, s, orig, CORRECTED_LINES)
    assert refusal.code == "ACCOUNTS_NOT_IN_CHART"

  async def test_seeds_a_standard_bas_account_missing_from_the_chart_and_proceeds(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed_company(session)
    await insert_accounts(session, s.company_id, s.user_id, "1930", "5410")
    orig = await original_entry(session, s)
    calls: list[tuple[Any, ...]] = []

    async def backfill(session: AsyncSession, company_id: Any, user_id: Any, numbers: list[str]) -> list[str]:
      calls.append((company_id, user_id, numbers))
      await insert_accounts(session, s.company_id, s.user_id, *numbers)
      return list(numbers)

    monkeypatch.setattr(account_backfill, "backfill_standard_bas_accounts", backfill)
    result = await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    assert result["corrected"]["correction_of_id"] == orig
    assert calls == [(s.company_id, s.user_id, ["5420"])]

  async def test_emits_journal_entry_corrected_event(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s)
    with heard("journal_entry.corrected") as seen:
      await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    [(_, payload)] = seen
    assert (str(payload.user_id), str(payload.company_id)) == (str(s.user_id), str(s.company_id))
    assert payload.keep_learned_templates is None

  @HEAD
  async def test_carries_keep_learned_templates_on_the_corrected_event_when_the_caller_is_a_system_step(self, session: AsyncSession) -> None:
    """crm#1858."""
    s = await seeded(session)
    orig = await original_entry(session, s)
    with heard("journal_entry.corrected") as seen:
      await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES, keep_learned_templates=True)
    assert [payload.keep_learned_templates for _, payload in seen] == [True]

  @HEAD
  async def test_emits_journal_entry_committed_for_the_storno_and_the_corrected_verifikat_before_corrected(self, session: AsyncSession) -> None:
    """accounted#58: the correction posts two verifikat and announced neither, so committed webhooks missed them."""
    s = await seeded(session)
    orig = await original_entry(session, s)
    with heard("journal_entry.committed", "journal_entry.corrected") as seen:
      result = await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    assert [name for name, _ in seen] == ["journal_entry.committed", "journal_entry.committed", "journal_entry.corrected"]
    for (_, payload), key in zip(seen, ("reversal", "corrected"), strict=False):
      assert (payload.entry, str(payload.user_id), str(payload.company_id)) == (result[key], str(s.user_id), str(s.company_id))

  @HEAD
  async def test_refuses_a_correction_in_a_locked_year_before_drawing_a_voucher_number(self, session: AsyncSession) -> None:
    """The period-lock trigger refused the storno insert only after the counter had moved on: an undocumented gap (BFNAR
    2013:2). 2026 is open, but without in_first_open_period_when_locked the storno is never moved there."""
    s = await seeded(session)
    orig = await locked_original(session, s)
    assert isinstance(await refused_untouched(session, s, orig, CORRECTED_LINES), TargetPeriodLockedError)

  @HEAD
  async def test_asks_the_register_check_with_the_original_and_where_its_storno_lands(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s)
    asked = spy_register_check(monkeypatch)
    await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    [(company_id, original, target)] = asked
    assert (str(company_id), original["id"], original["source_type"], target.moved) == (str(s.company_id), orig, "manual", False)

  @HEAD
  async def test_refuses_an_opening_balance_verifikat_its_register_corrects_before_anything_is_written(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s, source_type="opening_balance", entry_date="2026-01-01")
    await session.execute(
      text("UPDATE fiscal_periods SET opening_balance_entry_id = CAST(:e AS uuid), opening_balances_set = true WHERE id = :fp"),
      {"e": orig, "fp": s.fiscal_period_id},
    )
    refusal = await refused_untouched(session, s, orig, CORRECTED_LINES)
    assert isinstance(refusal, OpeningBalanceCorrectionOwnFlowError)
    assert str(cast(Any, refusal).fiscalPeriodId) == str(s.fiscal_period_id)

  @HEAD
  async def test_refuses_a_salary_payment_verifikat_its_register_corrects_before_anything_is_written(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig, run = await booked_salary_run(session, s)
    refusal = await refused_untouched(session, s, orig, CORRECTED_LINES)
    assert isinstance(refusal, SalaryRunCorrectionOwnFlowError)
    assert str(cast(Any, refusal).salaryRunId) == str(run)

  @HEAD
  async def test_writes_the_storno_of_a_legacy_negative_side_line_as_a_positive_line_on_the_opposite_side(self, session: AsyncSession) -> None:
    """A line booked before the non-negative CHECK (debit -0.25) was swapped as is into the storno, which the CHECK
    refuses: the rättelse failed where a plain storno worked. The CHECK keeps such a row out of the test database too, so
    the caller hands the original in."""
    s = await seeded(session, "3740")
    orig = await original_entry(session, s)
    stored = await engine.entry_with_lines(session, orig)
    assert stored is not None
    line = stored["lines"][0]
    legacy = [debit("5410", 1000.25), debit("3740", -0.25), credit("1930", 1000)]
    original = {**stored, "lines": [{**line, "account_id": None, **facts, "sort_order": index} for index, facts in enumerate(legacy)]}
    result = await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES, preloaded_original=original)
    storno = await stored_lines(session, result["reversal"]["id"], "account_number", "debit_amount", "credit_amount", "line_description")
    assert [ln[:3] for ln in storno] == [("5410", 0, 1000.25), ("3740", 0.25, 0), ("1930", 1000, 0)]
    assert all(ln[3].startswith("Storno: ") for ln in storno)

  @HEAD
  async def test_keeps_amount_in_currency_0_on_foreign_lines_of_the_storno_and_the_rattelse(self, session: AsyncSession) -> None:
    """#3517: a revaluation leg on a USD cash account keeps 0 on both new verifikat; NULL made it unconvertible in the
    account's reconciliation."""
    s = await seeded(session, "1932", "3960")
    orig = await foreign_original(session, s, debit("1932", 812.4, currency="USD", amount_in_currency=0), credit("3960", 812.4))
    revaluation = [
      debit("1932", 790.1, currency="USD", amount_in_currency=0),
      credit("3960", 790.1, currency="SEK", amount_in_currency=0),
    ]
    result = await correct_entry(session, s.company_id, s.user_id, orig, revaluation)
    for key in ("reversal", "corrected"):
      assert await stored_lines(session, result[key]["id"], "account_number", "currency", "amount_in_currency") == [("1932", "USD", 0), ("3960", "SEK", None)]

  async def test_stores_the_corrected_lines_as_the_balance_check_read_them_a_half_ore_up(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s)
    lines = [debit("5420", 1.005, currency="USD", amount_in_currency=10.075), credit("1930", 1.01)]
    result = await correct_entry(session, s.company_id, s.user_id, orig, lines)
    assert await stored_lines(session, result["corrected"]["id"], "debit_amount", "credit_amount", "amount_in_currency") == [(1.01, 0, 10.08), (0, 1.01, None)]


async def locked_original(session: AsyncSession, s: Seeded, **kwargs: Any) -> str:
  """A posted verifikat A12 of 2025-03-15 in a year locked since; 2026 is open."""
  p2025 = await insert_period(session, s.company_id, s.user_id, "2025-01-01", "2025-12-31", name="2025")
  orig = await original_entry(session, replace(s, fiscal_period_id=p2025), number=12, entry_date="2025-03-15", **kwargs)
  await lock_period(session, p2025)
  return orig


async def lock_period(session: AsyncSession, period_id: UUID) -> None:
  await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": period_id})


async def booked_salary_run(session: AsyncSession, s: Seeded, entry_date: str = "2026-06-15", number: int = 1) -> tuple[str, UUID]:
  """A posted salary_payment verifikat and the booked run that names it."""
  run, day = uuid4(), date.fromisoformat(entry_date)
  orig = await original_entry(session, s, source_type="salary_payment", source_id=run, entry_date=entry_date, number=number)
  await session.execute(
    text("""
      INSERT INTO salary_runs (id, company_id, user_id, period_year, period_month, payment_date, status, salary_entry_id)
      VALUES (:id, :c, :u, :year, :month, :day, 'booked', CAST(:e AS uuid))
    """),
    {"id": run, "c": s.company_id, "u": s.user_id, "year": day.year, "month": day.month, "day": day, "e": orig},
  )
  return orig, run


def spy_register_check(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
  """The register check, run for real: (company_id, original, target) of each call."""
  asked: list[tuple[Any, ...]] = []
  module = head_module("own_correction_flow")
  real = module.assert_no_own_correction_flow

  async def recorded(session: AsyncSession, *args: Any) -> None:
    asked.append(args)
    await real(session, *args)

  replace_everywhere(monkeypatch, module, "assert_no_own_correction_flow", recorded)
  return asked


class TestAnOriginalWhoseOwnDateIsLocked:
  """The person's doors (in_first_open_period_when_locked): a verifikat in a locked or closed year is corrected by a
  storno and a corrected verifikat dated in the first open period, naming the original, and nothing is written to the
  original or its year."""

  @pytest.fixture(autouse=True)
  def _today(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storno_target, "today_iso_stockholm", lambda: "2026-11-24")

  async def _correct(self, session: AsyncSession, s: Seeded, orig: str, lines: list[dict[str, Any]] | None = None, **options: Any) -> dict[str, Any]:
    return await correct_entry(session, s.company_id, s.user_id, orig, lines or CORRECTED_LINES, in_first_open_period_when_locked=True, **options)

  @HEAD
  async def test_dates_both_new_verifikat_in_the_first_open_period_names_the_original_and_writes_nothing_to_it(self, session: AsyncSession) -> None:
    s = await seeded(session)
    p2025 = await insert_period(session, s.company_id, s.user_id, "2025-01-01", "2025-12-31", name="2025")
    orig = await original_entry(session, replace(s, fiscal_period_id=p2025), number=12, entry_date="2025-03-15")
    tx, link = await anchored_bank_row(session, s, orig, transaction_date=date(2025, 3, 15))
    invoice = await insert_invoice(session, s, UUID(orig))
    await insert_payment(session, s, invoice, UUID(orig), "2025-03-15")
    document = await insert_document(session, s, UUID(orig))
    await lock_period(session, p2025)

    result = await self._correct(session, s, orig)

    storno, corrected = await written(session, s)
    open_year = {"fiscal_period_id": str(s.fiscal_period_id), "entry_date": "2026-11-24", "status": "posted"}
    assert storno == storno | open_year | {"reverses_id": orig, "description": "Storno av verifikat A12 (2025-03-15): Test purchase"}
    assert corrected == corrected | open_year | {"correction_of_id": orig, "description": "Rättelse av verifikat A12 (2025-03-15): Test purchase"}
    # No compare-and-set on the original, no relink out of its year.
    original = next(r for r in await rows(session, s) if r["id"] == orig)
    assert (original["status"], original["reversed_by_id"]) == ("posted", None)
    for table, row_id in (("transactions", tx), ("transaction_voucher_links", link), ("invoices", UUID(invoice)), ("document_attachments", document)):
      assert await scalar(session, f"SELECT journal_entry_id::text FROM {table} WHERE id = :id", id=row_id) == orig, table
    assert await scalar(session, "SELECT journal_entry_id::text FROM invoice_payments WHERE invoice_id = :id", id=UUID(invoice)) == orig
    assert (result["reversal"]["id"], result["corrected"]["id"]) == (storno["id"], corrected["id"])
    assert set(result) == {"reversal", "corrected"}

  @HEAD
  async def test_corrects_a_booked_payroll_runs_verifikat_here_with_no_register_read(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """Korrigera lönekörning reverses on the original's own date, which takes no write here: the moved rättelse is the
    way, and the register is not read."""
    s = await seeded(session)
    p2025 = await insert_period(session, s.company_id, s.user_id, "2025-01-01", "2025-12-31", name="2025")
    orig, _ = await booked_salary_run(session, replace(s, fiscal_period_id=p2025), "2025-03-15", number=12)
    await lock_period(session, p2025)
    asked = spy_register_check(monkeypatch)
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
      statements.append(statement)

    connection = (await session.connection()).sync_connection
    sa_event.listen(connection, "before_cursor_execute", record)
    try:
      result = await self._correct(session, s, orig)
    finally:
      sa_event.remove(connection, "before_cursor_execute", record)
    [(_, original, target)] = asked
    assert (original["id"], original["source_type"]) == (orig, "salary_payment")
    assert (target.date, target.fiscal_period_id, target.moved) == ("2026-11-24", str(s.fiscal_period_id), True)
    assert [q for q in statements if "salary_runs" in q] == []
    assert result["corrected"]["correction_of_id"] == orig

  @HEAD
  async def test_keeps_the_persons_own_text_and_puts_the_reference_after_it(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await locked_original(session, s)
    result = await self._correct(session, s, orig, description="Kontorsmaterial, rätt konto")
    assert result["corrected"]["description"] == "Kontorsmaterial, rätt konto (rättelse av verifikat A12 (2025-03-15))"

  def _another_storno_stands(self, monkeypatch: pytest.MonkeyPatch) -> None:
    """A concurrent correction's storno got its number first: two transactions, which one test session cannot hold."""

    async def lost(*_: Any) -> bool:
      return False

    replace_everywhere(monkeypatch, storno_target, "is_standing_storno", lost)

  @HEAD
  async def test_cancels_its_storno_and_posts_no_rattelse_when_another_storno_stands_for_the_original(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seeded(session)
    orig = await locked_original(session, s)
    self._another_storno_stands(monkeypatch)
    cancel = spy_cancel(monkeypatch)
    with pytest.raises(EntryAlreadyReversedError):
      await self._correct(session, s, orig)
    (reversal,) = await written(session, s)
    assert cancel.calls == [reversal["id"]]
    assert reversal["status"] == "cancelled"

  @HEAD
  async def test_says_so_when_the_storno_that_does_not_stand_cannot_be_cancelled(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session)
    orig = await locked_original(session, s)
    self._another_storno_stands(monkeypatch)
    spy_cancel(monkeypatch, {"message": "refused"})
    with pytest.raises(BookkeepingDatabaseError) as err:
      await self._correct(session, s, orig)
    (reversal,) = await written(session, s)
    assert reversal["id"] in str(cast(Any, err.value).cause)

  @HEAD
  async def test_refuses_the_same_lines_again_the_original_still_stands_in_its_year(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await locked_original(session, s)
    refusal = await refused_untouched(session, s, orig, [debit("5410", 1000), credit("1930", 1000)], in_first_open_period_when_locked=True)
    assert meaningless(refusal) == ("MEANINGLESS_CORRECTION", "identical_to_original")


# #2364: a bank row has two anchors (transactions.journal_entry_id and the transaction_voucher_links junction). Both
# must follow the correction, or the original keeps its link and the row reads double-anchored.


async def anchored_bank_row(session: AsyncSession, s: Seeded, entry_id: str, **kwargs: Any) -> tuple[UUID, UUID]:
  tx = await insert_transaction(session, s.company_id, s.user_id, amount=-1000, journal_entry_id=UUID(entry_id), **kwargs)
  link = uuid4()
  await session.execute(
    text("""
      INSERT INTO transaction_voucher_links (id, user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
      VALUES (:id, :u, :c, :t, CAST(:je AS uuid), -1000, 'bank_line')
    """),
    {"id": link, "u": s.user_id, "c": s.company_id, "t": tx, "je": entry_id},
  )
  return tx, link


class TestBankAnchorsFollowTheCorrection:
  async def test_re_points_the_original_entrys_transaction_voucher_links_rows_to_the_corrected_entry_scoped_by_company(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    released = spy_release(monkeypatch)
    s = await seeded(session)
    other = await seeded(session)
    orig = await original_entry(session, s)
    foreign_orig = await original_entry(session, other)
    tx, link = await anchored_bank_row(session, s, orig)
    _, foreign_link = await anchored_bank_row(session, other, foreign_orig)
    result = await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    corrected = result["corrected"]["id"]
    assert await scalar(session, "SELECT journal_entry_id::text FROM transaction_voucher_links WHERE id = :id", id=link) == corrected
    # The pointer column still follows the correction the way it always did.
    assert await scalar(session, "SELECT journal_entry_id::text FROM transactions WHERE id = :id", id=tx) == corrected
    assert await scalar(session, "SELECT journal_entry_id::text FROM transaction_voucher_links WHERE id = :id", id=foreign_link) == foreign_orig
    assert "transactionRelinkError" not in result
    # Everything moved: nothing is left on the original to release.
    assert released == []

  @HEAD
  async def test_moves_the_payment_rows_of_the_original_to_the_corrected_entry(self, session: AsyncSession) -> None:
    """PH 227: they stayed on the reversed original."""
    s = await seeded(session)
    orig = await original_entry(session, s)
    invoice = await insert_invoice(session, s)
    await insert_payment(session, s, invoice, UUID(orig))
    result = await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    assert await scalar(session, "SELECT journal_entry_id::text FROM invoice_payments WHERE invoice_id = :id", id=UUID(invoice)) == result["corrected"]["id"]
    assert "recordRelinkError" not in result

  @HEAD
  async def test_moves_the_records_the_original_books_to_the_corrected_entry(self, session: AsyncSession) -> None:
    """Each by its own verifikat pointer: the corrected verifikat is the one that books them now."""
    s = await seeded(session)
    orig = await original_entry(session, s)
    invoice = await insert_invoice(session, s, UUID(orig))
    item = await scalar(
      session,
      "INSERT INTO invoice_inbox_items (user_id, company_id, created_journal_entry_id) VALUES (:u, :c, :e) RETURNING id",
      u=s.user_id,
      c=s.company_id,
      e=UUID(orig),
    )
    corrected = (await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES))["corrected"]["id"]
    assert await scalar(session, "SELECT journal_entry_id::text FROM invoices WHERE id = :id", id=UUID(invoice)) == corrected
    assert await scalar(session, "SELECT created_journal_entry_id::text FROM invoice_inbox_items WHERE id = :id", id=item) == corrected

  @HEAD
  async def test_keeps_the_posted_correction_when_the_relink_of_the_records_it_books_fails(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s)
    await insert_invoice(session, s, UUID(orig))
    document = await insert_document(session, s, UUID(orig))
    await raise_on_update(session, "invoices", "KONTANTMETOD_CARRY_LINK_LOCKED")
    result = await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    assert [e["status"] for e in await written(session, s)] == ["posted", "posted"]
    # The failure is on the result, like the bank row and underlag relinks.
    assert result["recordRelinkError"] == "KONTANTMETOD_CARRY_LINK_LOCKED"
    # The underlag still follows: the relinks do not depend on each other.
    assert await scalar(session, "SELECT journal_entry_id::text FROM document_attachments WHERE id = :id", id=document) == result["corrected"]["id"]

  @HEAD
  async def test_surfaces_a_payment_row_relink_failure_on_the_result_the_same_way(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s)
    await insert_payment(session, s, await insert_invoice(session, s), UUID(orig))
    await raise_on_update(session, "invoice_payments", "permission denied for table invoice_payments")
    result = await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    assert result["corrected"]["status"] == "posted"
    assert result["recordRelinkError"] == "permission denied for table invoice_payments"

  @HEAD
  async def test_surfaces_a_junction_relink_failure_on_the_result_instead_of_throwing(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """The correction chain stays traceable."""
    released = spy_release(monkeypatch)
    s = await seeded(session)
    orig = await original_entry(session, s)
    tx, _ = await anchored_bank_row(session, s, orig)
    await raise_on_update(session, "transaction_voucher_links", "permission denied for table transaction_voucher_links")
    result = await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    assert result["corrected"]["correction_of_id"] == orig
    assert await scalar(session, "SELECT journal_entry_id::text FROM transactions WHERE id = :id", id=tx) == result["corrected"]["id"]
    assert result["transactionRelinkError"] == "permission denied for table transaction_voucher_links"
    assert released == [orig]

  async def test_surfaces_a_pointer_relink_failure_the_same_way_and_still_attempts_the_junction_relink(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s)
    _, link = await anchored_bank_row(session, s, orig)
    await raise_on_update(session, "transactions", "pointer relink failed")
    result = await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    assert result["transactionRelinkError"] == "pointer relink failed"
    assert await scalar(session, "SELECT journal_entry_id::text FROM transaction_voucher_links WHERE id = :id", id=link) == result["corrected"]["id"]

  @HEAD
  async def test_releases_the_bank_row_back_to_att_bokfora_when_the_correction_no_longer_books_its_bank_leg(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """crm#1433: a purchase booked from the bank row (cost / 1930) corrected into a supplier invoice (cost / 2440).
    guard_cash_transaction_binding refuses to anchor the row on a verifikat without its bank leg; the row stayed on the
    reversed original, read as booked, and could be neither unlinked nor stornoed."""
    s = await seeded(session, "2440")
    orig = await original_entry(session, s)
    cash = await insert_cash_account(session, s.company_id, "1930", is_primary=True)
    tx, _ = await anchored_bank_row(session, s, orig, cash_account_id=cash)
    released = spy_release(monkeypatch)
    result = await correct_entry(session, s.company_id, s.user_id, orig, [debit("5410", 1000), credit("2440", 1000)])
    assert result["corrected"]["status"] == "posted"
    assert result["transactionRelinkError"] == "BANK_ANCHOR_SETTLEMENT_CHANGED"
    assert released == [orig]
    assert await scalar(session, "SELECT journal_entry_id FROM transactions WHERE id = :id", id=tx) is None
    assert await scalar(session, "SELECT count(*) FROM transaction_voucher_links WHERE transaction_id = :id", id=tx) == 0

  @HEAD
  async def test_refuses_a_correction_that_moves_the_bank_leg_to_another_bank_account_before_anything_is_written(self, session: AsyncSession) -> None:
    # 1930 to 1931: the bank row says the money moved on 1930. Released, the row would invite booking the same money twice.
    s = await seeded(session, "1931")
    orig = await original_entry(session, s)
    cash = await insert_cash_account(session, s.company_id, "1930", is_primary=True)
    tx, _ = await anchored_bank_row(session, s, orig, cash_account_id=cash)
    refusal = await refused_untouched(session, s, orig, [debit("5410", 1000), credit("1931", 1000)])
    assert isinstance(refusal, CorrectionBankAccountChangedError)
    assert (cast(Any, refusal).bankAccount, cast(Any, refusal).movedTo) == ("1930", ["1931"])
    assert await scalar(session, "SELECT journal_entry_id::text FROM transactions WHERE id = :id", id=tx) == orig


class TestDatePeriodOverride:
  """correctEntry: date/period override (the recordate engine). The identical lines are allowed here because the
  date is the change (a wrong-year fix keeps the lines untouched)."""

  IDENTICAL = [{"account_number": "5410", "debit_amount": 1000, "credit_amount": 0}, {"account_number": "1930", "debit_amount": 0, "credit_amount": 1000}]

  async def test_re_books_the_corrected_entry_in_the_target_period_and_date_while_the_storno_stays_in_the_original_period(self, session: AsyncSession) -> None:
    s = await seeded(session)
    p2027 = await insert_period(session, s.company_id, s.user_id, "2027-01-01", "2027-12-31", name="2027")
    orig = await original_entry(session, s, description="Webbhotell")
    result = await correct_entry(session, s.company_id, s.user_id, orig, self.IDENTICAL, new_entry_date="2027-06-15", new_fiscal_period_id=str(p2027))
    assert result["corrected"] is not None
    entries = await written(session, s)
    assert [(e["source_type"], e["fiscal_period_id"], e["entry_date"]) for e in entries] == [
      ("storno", str(s.fiscal_period_id), "2026-06-15"),
      ("correction", str(p2027), "2027-06-15"),
    ]

  async def test_rejects_when_the_new_date_falls_outside_the_target_period_bounds(self, session: AsyncSession) -> None:
    s = await seeded(session)
    p2027 = await insert_period(session, s.company_id, s.user_id, "2027-01-01", "2027-05-31", name="2027")
    orig = await original_entry(session, s, description="Webbhotell")
    with pytest.raises(Exception) as err:
      await correct_entry(session, s.company_id, s.user_id, orig, self.IDENTICAL, new_entry_date="2027-06-15", new_fiscal_period_id=str(p2027))
    assert err.value.code == "ENTRY_DATE_OUTSIDE_FISCAL_PERIOD"  # type: ignore[attr-defined]
    # No storno was written.
    assert await written(session, s) == []

  async def test_rejects_when_the_target_period_cannot_be_found(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s, description="Webbhotell")
    with pytest.raises(Exception) as err:
      await correct_entry(session, s.company_id, s.user_id, orig, self.IDENTICAL, new_entry_date="2027-06-15", new_fiscal_period_id=str(uuid4()))
    assert err.value.code == "FISCAL_PERIOD_NOT_FOUND"  # type: ignore[attr-defined]


class TestDimensionOnlyCorrections:
  """A wrong tag in a locked period can only be fixed by storno plus correction (the retag path is open-period only),
  so a correction that changes nothing but a line's dimensions bag is a real change. The bag is compared normalized:
  key order, '01' vs '1', the deprecated aliases and an empty value vs a missing key are not differences."""

  TAGGED = (Line("4010", debit_amount=1000, dimensions={"1": "KS01", "6": "P001"}), Line("1930", credit_amount=1000))

  async def test_accepts_a_correction_that_only_moves_a_line_to_another_project(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s, description="Material", lines=self.TAGGED)
    retagged = [
      {"account_number": "4010", "debit_amount": 1000, "credit_amount": 0, "dimensions": {"1": "KS01", "6": "P002"}},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 1000},
    ]
    result = await correct_entry(session, s.company_id, s.user_id, orig, retagged)
    assert result["corrected"] is not None
    assert dict(await line_bags(session, result["corrected"]["id"]))["4010"] == {"1": "KS01", "6": "P002"}

  async def test_accepts_a_correction_that_only_removes_a_tag(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s, description="Material", lines=self.TAGGED)
    untagged = [
      {"account_number": "4010", "debit_amount": 1000, "credit_amount": 0, "dimensions": {"1": "KS01"}},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 1000},
    ]
    result = await correct_entry(session, s.company_id, s.user_id, orig, untagged)
    assert result["corrected"] is not None

  async def test_still_rejects_lines_identical_up_to_key_order_aliases_leading_zeros_and_empty_values(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s, description="Material", lines=self.TAGGED)
    same_bag = [
      {"account_number": "4010", "debit_amount": 1000, "credit_amount": 0, "cost_center": "KS01", "dimensions": {"06": "P001", "7": ""}},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 1000, "dimensions": {}},
    ]
    with pytest.raises(MeaninglessCorrectionError) as err:
      await correct_entry(session, s.company_id, s.user_id, orig, same_bag)
    assert (err.value.code, err.value.reason) == ("MEANINGLESS_CORRECTION", "identical_to_original")  # type: ignore[attr-defined]
    assert await written(session, s) == []


class TestTheCorrectionKeepsWhatTheUserSaidAboutTheEvent:
  """crm#1078: a rättelse is the same affärshändelse booked right, so the note follows it onto the correcting verifikat.
  The last two cases guard the class: the header is built from CORRECTION_COLUMN_POLICY, so a column is carried or left
  behind on purpose."""

  NOTE = "Deltagare: två kunder. Syfte: genomgång av avtalet."

  async def _noted(self, session: AsyncSession, s: Seeded, notes: str | None) -> str:
    orig = await original_entry(session, s, description="Lunch")
    await engine.set_entry_notes(session, s.company_id, orig, notes)
    return orig

  @HEAD
  async def test_carries_the_note_of_the_corrected_verifikat_onto_the_correction(self, session: AsyncSession) -> None:
    s = await seeded(session)
    result = await correct_entry(session, s.company_id, s.user_id, await self._noted(session, s, self.NOTE), CORRECTED_LINES)
    assert (result["corrected"]["source_type"], result["corrected"]["notes"]) == ("correction", self.NOTE)

  @HEAD
  async def test_keeps_the_note_when_the_caller_rewrites_the_verifikationstext(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await self._noted(session, s, self.NOTE)
    result = await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES, description="Rättelse: representation")
    assert (result["corrected"]["description"], result["corrected"]["notes"]) == ("Rättelse: representation", self.NOTE)

  async def test_writes_no_note_on_the_storno_it_cancels_the_event_it_is_not_the_event(self, session: AsyncSession) -> None:
    s = await seeded(session)
    result = await correct_entry(session, s.company_id, s.user_id, await self._noted(session, s, self.NOTE), CORRECTED_LINES)
    assert (result["reversal"]["source_type"], result["reversal"]["notes"]) == ("storno", None)

  async def test_leaves_the_correction_without_a_note_when_the_original_has_none(self, session: AsyncSession) -> None:
    s = await seeded(session)
    result = await correct_entry(session, s.company_id, s.user_id, await self._noted(session, s, None), CORRECTED_LINES)
    assert result["corrected"]["notes"] is None

  @HEAD
  async def test_carries_the_note_from_an_original_the_caller_already_loaded_the_recordate_path(self, session: AsyncSession) -> None:
    s = await seeded(session)
    p2027 = await insert_period(session, s.company_id, s.user_id, "2027-01-01", "2027-12-31", name="2027")
    orig = await self._noted(session, s, self.NOTE)
    preloaded = await engine.entry_with_lines(session, orig)
    result = await correct_entry(
      session,
      s.company_id,
      s.user_id,
      orig,
      CORRECTED_LINES,
      new_entry_date="2027-06-15",
      new_fiscal_period_id=str(p2027),
      preloaded_original=preloaded,
    )
    corrected = result["corrected"]
    assert (corrected["entry_date"], corrected["fiscal_period_id"], corrected["notes"]) == ("2027-06-15", str(p2027), self.NOTE)

  def _columns_with_policy(self, *policies: str) -> list[str]:
    policy = head_module("correction_column_policy").CORRECTION_COLUMN_POLICY
    return sorted(column for column, p in policy.items() if p in policies)

  @HEAD
  async def test_builds_the_correction_header_from_exactly_the_written_and_carried_columns_of_the_policy(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await self._noted(session, s, self.NOTE)
    recorder = Recorder()

    def headers(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
      if "INSERT INTO journal_entries" in statement:
        recorder.on_execute(conn, cursor, statement, *rest)

    connection = (await session.connection()).sync_connection
    sa_event.listen(connection, "before_cursor_execute", headers)
    try:
      await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    finally:
      sa_event.remove(connection, "before_cursor_execute", headers)
    # A column added to the insert must be classified, and a column classified as written or carried must reach it.
    _, (_, _, correction) = recorder.writes
    assert sorted(correction) == self._columns_with_policy("written", "carried")

  @HEAD
  async def test_carries_every_column_the_policy_marks_as_carried_whatever_it_holds(self, session: AsyncSession) -> None:
    carried = self._columns_with_policy("carried")
    assert "notes" in carried
    s = await seeded(session)
    orig = await self._noted(session, s, None)
    stored = await engine.entry_with_lines(session, orig)
    assert stored is not None
    sentinel = {column: f"carried:{column}" for column in carried}
    result = await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES, preloaded_original={**stored, **sentinel})
    assert {column: result["corrected"][column] for column in carried} == sentinel


EUR = {"currency": "EUR", "amount_in_currency": 100, "exchange_rate": 11.29}
EUR_90 = {"currency": "EUR", "amount_in_currency": 90, "exchange_rate": 12.5444}


class TestCurrencyOnlyCorrections:
  """crm#2161: a 1510 line booked without the invoice's currency cannot be linked to a foreign-currency invoice. The
  rättelse that adds the currency kept the accounts and kronor, so it was refused as identical to the original and the
  only way out was a storno and a new voucher by hand."""

  SEK_ORIGINAL = (debit("2999", 1129), credit("1510", 1129))
  EUR_ORIGINAL = (debit("2999", 1129), credit("1510", 1129, **EUR))
  WITH_EUR = [debit("2999", 1129), credit("1510", 1129, **EUR)]

  async def _seed(self, session: AsyncSession, lines: tuple[dict[str, Any], ...]) -> tuple[Seeded, str]:
    s = await seeded(session, "1510", "2999", "1932", "3960")
    return s, await foreign_original(session, s, *lines)

  @HEAD
  async def test_accepts_a_correction_that_only_gives_a_line_its_currency_and_stores_it(self, session: AsyncSession) -> None:
    s, orig = await self._seed(session, self.SEK_ORIGINAL)
    result = await correct_entry(session, s.company_id, s.user_id, orig, self.WITH_EUR)
    lines = await stored_lines(session, result["corrected"]["id"], "account_number", "currency", "amount_in_currency", "exchange_rate")
    assert lines[1] == ("1510", "EUR", 100, 11.29)

  @HEAD
  async def test_accepts_a_correction_that_only_changes_the_amount_in_the_currency(self, session: AsyncSession) -> None:
    s, orig = await self._seed(session, (debit("2999", 1129), credit("1510", 1129, **EUR_90)))
    assert (await correct_entry(session, s.company_id, s.user_id, orig, self.WITH_EUR))["corrected"] is not None

  async def test_still_rejects_lines_whose_currency_amount_and_rate_are_the_stored_ones(self, session: AsyncSession) -> None:
    s, orig = await self._seed(session, self.EUR_ORIGINAL)
    assert meaningless(await refused_untouched(session, s, orig, self.WITH_EUR)) == ("MEANINGLESS_CORRECTION", "identical_to_original")

  async def test_still_rejects_the_amounts_restated_without_currency_on_a_foreign_currency_original_no_silent_strip(self, session: AsyncSession) -> None:
    """The correction dialog sends account, amounts and text only: no change, and no kronor copy of the EUR line."""
    s, orig = await self._seed(session, self.EUR_ORIGINAL)
    dialog = [debit("2999", 1129, line_description="Kundbetalning"), credit("1510", 1129)]
    assert meaningless(await refused_untouched(session, s, orig, dialog)) == ("MEANINGLESS_CORRECTION", "identical_to_original")

  @HEAD
  async def test_accepts_a_correction_that_explicitly_sets_a_foreign_line_back_to_kronor(self, session: AsyncSession) -> None:
    s, orig = await self._seed(session, self.EUR_ORIGINAL)
    result = await correct_entry(session, s.company_id, s.user_id, orig, [debit("2999", 1129), credit("1510", 1129, currency="SEK")])
    assert result["corrected"] is not None

  @HEAD
  async def test_refuses_a_currency_only_correction_that_leaves_out_the_currency_of_a_foreign_line_no_silent_strip(self, session: AsyncSession) -> None:
    # A currency stated on the 2999 line makes the correction a change; the 1510 line, restated without its EUR, would
    # post in kronor.
    s, orig = await self._seed(session, self.EUR_ORIGINAL)
    one_left_out = [debit("2999", 1129, **EUR), credit("1510", 1129)]
    assert meaningless(await refused_untouched(session, s, orig, one_left_out)) == ("MEANINGLESS_CORRECTION", "currency_incomplete")

  @HEAD
  async def test_refuses_a_new_rate_on_one_of_two_foreign_lines_when_the_other_leaves_out_its_currency(self, session: AsyncSession) -> None:
    s, orig = await self._seed(session, (debit("2999", 2258), credit("1510", 1129, **EUR), credit("1510", 1129, **EUR)))
    proposed = [debit("2999", 2258), credit("1510", 1129, **EUR_90), credit("1510", 1129)]
    assert meaningless(await refused_untouched(session, s, orig, proposed)) == ("MEANINGLESS_CORRECTION", "currency_incomplete")

  async def test_still_rejects_an_agent_restating_a_foreign_line_with_nulls_coerced_to_0_no_silent_strip(self, session: AsyncSession) -> None:
    """The MCP doors turn amount_in_currency: null into 0. That is no currency."""
    s, orig = await self._seed(session, self.EUR_ORIGINAL)
    zeros = {"amount_in_currency": 0, "exchange_rate": 0}
    refusal = await refused_untouched(session, s, orig, [debit("2999", 1129, **zeros), credit("1510", 1129, **zeros)])
    assert meaningless(refusal) == ("MEANINGLESS_CORRECTION", "identical_to_original")

  @HEAD
  async def test_refuses_a_bare_line_when_a_same_amount_original_is_foreign_even_if_another_one_is_kronor(self, session: AsyncSession) -> None:
    # Which original the bare 1510 restates cannot be told: it may be the EUR one.
    s, orig = await self._seed(session, (debit("2999", 2258), credit("1510", 1129), credit("1510", 1129, **EUR)))
    proposed = [debit("2999", 2258), credit("1510", 1129, **EUR_90), credit("1510", 1129)]
    assert meaningless(await refused_untouched(session, s, orig, proposed)) == ("MEANINGLESS_CORRECTION", "currency_incomplete")

  @HEAD
  async def test_refuses_a_currency_only_correction_that_names_a_foreign_currency_without_its_amount_and_rate(self, session: AsyncSession) -> None:
    s, orig = await self._seed(session, self.SEK_ORIGINAL)
    refusal = await refused_untouched(session, s, orig, [debit("2999", 1129), credit("1510", 1129, currency="EUR")])
    assert meaningless(refusal) == ("MEANINGLESS_CORRECTION", "currency_incomplete")

  @HEAD
  async def test_accepts_the_currency_on_1510_when_a_foreign_revaluation_leg_is_restated_as_it_was(self, session: AsyncSession) -> None:
    leg = debit("1932", 1179, currency="USD", amount_in_currency=0)
    s, orig = await self._seed(session, (leg, credit("3960", 50), credit("1510", 1129)))
    result = await correct_entry(session, s.company_id, s.user_id, orig, [leg, credit("3960", 50), credit("1510", 1129, **EUR)])
    assert result["corrected"] is not None

  async def test_still_rejects_a_lowercase_code_or_a_rate_on_a_kronor_line_as_no_change(self, session: AsyncSession) -> None:
    s, orig = await self._seed(session, self.EUR_ORIGINAL)
    same = [debit("2999", 1129, currency="sek", exchange_rate=1), credit("1510", 1129, **{**EUR, "currency": "eur"})]
    assert meaningless(await refused_untouched(session, s, orig, same)) == ("MEANINGLESS_CORRECTION", "identical_to_original")

  async def test_still_rejects_kronor_lines_restated_with_an_explicit_sek_and_no_amount_in_currency(self, session: AsyncSession) -> None:
    s, orig = await self._seed(session, self.SEK_ORIGINAL)
    restated = [debit("2999", 1129, currency="SEK", amount_in_currency=0), credit("1510", 1129, currency="SEK")]
    assert meaningless(await refused_untouched(session, s, orig, restated)) == ("MEANINGLESS_CORRECTION", "identical_to_original")


class TestARattelseThatReversesTheOriginalAgain:
  """crm#1397: "Skapa ändringsverifikation" on a bank fee, with the original's lines swapped as the rättelse. The storno
  already reverses the original, so the fee ended at minus 100 kr. crm#1368: the user only wanted the right date."""

  SWAPPED = [credit("6570", 100), debit("1930", 100)]
  AS_BOOKED = [debit("6570", 100), credit("1930", 100)]

  async def _fee(self, session: AsyncSession) -> tuple[Seeded, str]:
    s = await seeded(session, "6570")
    lines = (Line("6570", debit_amount=100), Line("1930", credit_amount=100))
    return s, await original_entry(session, s, description="Bankavgift", entry_date="2026-10-27", lines=lines)

  def _spy_period(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The dates storno_service itself resolves a period for (not storno_target's own check of the original's date)."""
    asked: list[str] = []
    real = storno_service.resolve_period_status_for_date

    async def recorded(session: AsyncSession, company_id: Any, day: str) -> Any:
      asked.append(day)
      return await real(session, company_id, day)

    monkeypatch.setattr(storno_service, "resolve_period_status_for_date", recorded)
    return asked

  @HEAD
  async def test_refuses_the_original_with_debit_and_credit_swapped_before_anything_is_written(self, session: AsyncSession) -> None:
    s, orig = await self._fee(session)
    assert meaningless(await refused_untouched(session, s, orig, self.SWAPPED)) == ("MEANINGLESS_CORRECTION", "negates_original")

  @HEAD
  async def test_refuses_it_however_the_swapped_amounts_are_split_or_tagged(self, session: AsyncSession) -> None:
    s, orig = await self._fee(session)
    split = [credit("6570", 60, dimensions={"6": "P001"}), credit("6570", 40), debit("1930", 100)]
    assert meaningless(await refused_untouched(session, s, orig, split)) == ("MEANINGLESS_CORRECTION", "negates_original")

  @HEAD
  async def test_refuses_it_on_another_date_too_a_second_reversal_is_not_made_right_by_its_date(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s, orig = await self._fee(session)
    asked = self._spy_period(monkeypatch)
    refusal = await refused_untouched(session, s, orig, self.SWAPPED, new_entry_date="2026-07-27")
    assert meaningless(refusal) == ("MEANINGLESS_CORRECTION", "negates_original")
    assert asked == []

  @HEAD
  async def test_posts_the_swapped_lines_when_the_caller_says_the_original_had_the_sides_swapped(self, session: AsyncSession) -> None:
    s, orig = await self._fee(session)
    result = await correct_entry(session, s.company_id, s.user_id, orig, self.SWAPPED, sides_swapped=True)
    lines = await stored_lines(session, result["corrected"]["id"], "account_number", "debit_amount", "credit_amount")
    assert lines == [("6570", 0, 100), ("1930", 100, 0)]

  @HEAD
  async def test_moves_the_rattelse_to_the_date_the_user_gives_in_the_period_that_covers_it_the_storno_keeps_the_original_date(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s, orig = await self._fee(session)
    asked = self._spy_period(monkeypatch)
    await correct_entry(session, s.company_id, s.user_id, orig, self.AS_BOOKED, new_entry_date="2026-07-27")
    assert asked == ["2026-07-27"]
    assert [(e["source_type"], e["entry_date"], e["fiscal_period_id"]) for e in await written(session, s)] == [
      ("storno", "2026-10-27", str(s.fiscal_period_id)),
      ("correction", "2026-07-27", str(s.fiscal_period_id)),
    ]

  @HEAD
  async def test_refuses_a_rattelse_date_in_a_locked_period_before_anything_is_written(self, session: AsyncSession) -> None:
    s, orig = await self._fee(session)
    await session.execute(
      text("""
        INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through) VALUES (:c, :u, '2026-09-30')
        ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through
      """),
      {"c": s.company_id, "u": s.user_id},
    )
    assert isinstance(await refused_untouched(session, s, orig, self.AS_BOOKED, new_entry_date="2026-07-27"), TargetPeriodLockedError)

  @HEAD
  async def test_refuses_a_rattelse_date_in_a_closed_year(self, session: AsyncSession) -> None:
    s, orig = await self._fee(session)
    await insert_period(session, s.company_id, s.user_id, "2025-01-01", "2025-12-31", name="2025", is_closed=True, locked=True)
    assert isinstance(await refused_untouched(session, s, orig, self.AS_BOOKED, new_entry_date="2025-12-27"), TargetPeriodClosedError)

  async def test_treats_the_original_date_as_no_date_change_identical_lines_are_still_nothing_to_correct(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s, orig = await self._fee(session)
    asked = self._spy_period(monkeypatch)
    refusal = await refused_untouched(session, s, orig, self.AS_BOOKED, new_entry_date="2026-10-27")
    assert meaningless(refusal) == ("MEANINGLESS_CORRECTION", "identical_to_original")
    assert asked == []


class TestImportmomsWithoutItsRuta50Base:
  """#94: importmoms keeps its ruta 50 base through a rättelse. The booking doors refuse 2615/2625/2635 credited with no
  4545-4547 line (#83); a correction that kept or introduced the shape posted it anyway."""

  EU_PURCHASE_ON_2615 = (
    Line("4515", debit_amount=1000),
    Line("2645", debit_amount=250),
    Line("2615", credit_amount=250),
    Line("1930", credit_amount=1000),
  )

  async def _purchase(self, session: AsyncSession) -> tuple[Seeded, str]:
    s = await seeded(session, "4515", "5460", "2645", "2615", "2614")
    orig = await original_entry(session, s, description="EU-köp", entry_date="2026-03-17", lines=self.EU_PURCHASE_ON_2615)
    return s, orig

  def _chart(self, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The company's momsruta per account as the TS mocked it: the BAS map only, no account of its own. Returns its
    reads."""
    reads: list[Any] = []

    async def bas_only(_session: AsyncSession, company_id: Any) -> dict[str, Any]:
      reads.append(company_id)
      return {"mappingByAccount": {}, "explicitAccounts": set()}

    guard = head_module("import_vat_base")
    monkeypatch.setattr(vat_revenue_accounts, "fetch_dynamic_vat_accounts", bas_only)
    if hasattr(guard, "fetch_dynamic_vat_accounts"):
      monkeypatch.setattr(guard, "fetch_dynamic_vat_accounts", bas_only)
    return reads

  @HEAD
  async def test_refuses_corrected_lines_that_keep_2615_without_a_base_before_the_storno_is_written(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s, orig = await self._purchase(session)
    self._chart(monkeypatch)
    refusal = await refused_untouched(session, s, orig, [debit("5460", 1000), debit("2645", 250), credit("2615", 250), credit("1930", 1000)])
    assert isinstance(refusal, ImportVatWithoutBaseError)
    assert (refusal.code, cast(Any, refusal).importVatAccounts) == ("IMPORT_VAT_WITHOUT_BASE", ["2615"])
    assert "rättelsen" in str(refusal)

  @HEAD
  async def test_passes_a_rattelse_that_moves_the_fiktiv_moms_to_2614_the_importmoms_comes_out(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s, orig = await self._purchase(session)
    reads = self._chart(monkeypatch)
    to_2614 = [debit("4515", 1000), debit("2645", 250), credit("2614", 250), credit("1930", 1000)]
    assert (await correct_entry(session, s.company_id, s.user_id, orig, to_2614))["corrected"] is not None
    # No line credits importmoms: the chart is never read.
    assert reads == []

  @HEAD
  async def test_does_not_judge_a_pure_move_the_same_lines_on_another_date_recordate(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s, orig = await self._purchase(session)
    p2027 = await insert_period(session, s.company_id, s.user_id, "2027-01-01", "2027-05-31", name="2027")
    reads = self._chart(monkeypatch)
    same = [debit("4515", 1000), debit("2645", 250), credit("2615", 250), credit("1930", 1000)]
    # The target period is judged after the guard, so the guard let the move through.
    refusal = await refused_untouched(session, s, orig, same, new_entry_date="2027-06-15", new_fiscal_period_id=str(p2027))
    assert refusal.code == "ENTRY_DATE_OUTSIDE_FISCAL_PERIOD"
    assert reads == []


def _backfill_returning(seeded_numbers: list[str]) -> Any:
  async def backfill(session: AsyncSession, company_id: Any, user_id: Any, numbers: list[str]) -> list[str]:
    return seeded_numbers

  return backfill
