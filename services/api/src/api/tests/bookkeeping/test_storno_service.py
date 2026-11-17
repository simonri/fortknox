"""Port of src/lib/core/bookkeeping/__tests__/storno-service.test.ts (32 cases) against
api.bookkeeping.storno_service.correct_entry, on real rows.

The TS fed correctEntry a queued supabase mock (one result per query, in order) and mocked the engine's
validateBalance, getNextVoucherNumber and cancelOrphanedEntry. Here the original, its chart and periods are real rows
and the whole flow writes through the real engine; a TS step that "fails" is the engine function storno_service
calls for that step, replaced to fail the same way (insert_correction_entry_header, insert_entry_lines,
mark_entry_reversed). cancel_orphaned_entry runs for real, wrapped to record its calls; where the TS mocked a
refusal, the wrapper returns that refusal. A relink failure is a statement trigger on the table that raises the TS's
message (the DDL rolls back with the test). Other modules' stubs (dimensions, documents' relink, account backfill)
run as engine_fakes while they are PortStubs.
"""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.accounts import account_backfill
from api.bookkeeping import engine, storno_service
from api.bookkeeping.service import BookkeepingDatabaseError, CorrectionChainTooDeepError, MeaninglessCorrectionError
from api.bookkeeping.storno_service import correct_entry
from api.events.bus import event_bus
from api.tests.bookkeeping.conftest import insert_period
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs, insert_accounts
from api.tests.bookkeeping.journal_fixtures import entry
from api.tests.fixtures.pg import Line, Seeded, insert_transaction, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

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


class TestCorrectEntry:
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

  async def test_rejects_a_correction_whose_target_already_sits_3_links_deep_in_the_chain(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    # Christoffer case 2026-08-11: agents stacked rättelser 10 deep.
    s = await seeded(session)
    c3 = await self._chain_of_three(session, s)
    before = await rows(session, s)
    draws: list[Any] = []
    real = engine.get_next_voucher_number

    async def spy(*args: Any, **kwargs: Any) -> int:
      draws.append(args)
      return await real(*args, **kwargs)

    monkeypatch.setattr(engine, "get_next_voucher_number", spy)
    with pytest.raises(CorrectionChainTooDeepError) as err:
      await correct_entry(session, s.company_id, s.user_id, c3, CORRECTED_LINES)
    assert (err.value.code, err.value.depth, err.value.chainRootVoucher) == ("CORRECTION_CHAIN_TOO_DEEP", 3, "A1")  # type: ignore[attr-defined]
    # The guard fires before any write or voucher-number draw.
    assert await rows(session, s) == before
    assert draws == []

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
    draws: list[Any] = []
    monkeypatch.setattr(engine, "get_next_voucher_number", _recording(draws, engine.get_next_voucher_number))
    with pytest.raises(Exception) as err:
      await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    assert err.value.code == "ACCOUNTS_NOT_IN_CHART"  # type: ignore[attr-defined]
    # Nothing was written to the journal and no voucher number was drawn.
    assert await written(session, s) == []
    assert (
      await scalar(
        session, "SELECT count(*) FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id WHERE e.company_id = :c", c=s.company_id
      )
      == 2
    )
    assert draws == []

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
    seen: list[Any] = []

    async def handler(payload: Any, _session: Any = None) -> None:
      seen.append(payload)

    unsubscribe = event_bus.on("journal_entry.corrected", handler)
    try:
      await correct_entry(session, s.company_id, s.user_id, orig, CORRECTED_LINES)
    finally:
      unsubscribe()
    assert len(seen) == 1
    payload = seen[0]
    payload = getattr(payload, "payload", payload)
    assert (str(payload.user_id), str(payload.company_id)) == (str(s.user_id), str(s.company_id))


# #2364: a bank row has two anchors (transactions.journal_entry_id and the transaction_voucher_links junction). Both
# must follow the correction, or the original keeps its link and the row reads double-anchored.

BANK_SAFE_LINES = [
  {"account_number": "5420", "debit_amount": 1000, "credit_amount": 0},
  {"account_number": "1930", "debit_amount": 0, "credit_amount": 1000},
]


async def anchored_bank_row(session: AsyncSession, s: Seeded, entry_id: str) -> tuple[UUID, UUID]:
  tx = await insert_transaction(session, s.company_id, s.user_id, amount=-1000, journal_entry_id=UUID(entry_id))
  link = uuid4()
  await session.execute(
    text("""
      INSERT INTO transaction_voucher_links (id, user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
      VALUES (:id, :u, :c, :t, CAST(:je AS uuid), 1000, 'bank_line')
    """),
    {"id": link, "u": s.user_id, "c": s.company_id, "t": tx, "je": entry_id},
  )
  return tx, link


class TestBankAnchorsFollowTheCorrection:
  async def test_re_points_the_original_entrys_transaction_voucher_links_rows_to_the_corrected_entry_scoped_by_company(self, session: AsyncSession) -> None:
    s = await seeded(session)
    other = await seeded(session)
    orig = await original_entry(session, s)
    foreign_orig = await original_entry(session, other)
    tx, link = await anchored_bank_row(session, s, orig)
    _, foreign_link = await anchored_bank_row(session, other, foreign_orig)
    result = await correct_entry(session, s.company_id, s.user_id, orig, BANK_SAFE_LINES)
    corrected = result["corrected"]["id"]
    assert await scalar(session, "SELECT journal_entry_id::text FROM transaction_voucher_links WHERE id = :id", id=link) == corrected
    # The pointer column still follows the correction the way it always did.
    assert await scalar(session, "SELECT journal_entry_id::text FROM transactions WHERE id = :id", id=tx) == corrected
    assert await scalar(session, "SELECT journal_entry_id::text FROM transaction_voucher_links WHERE id = :id", id=foreign_link) == foreign_orig
    assert "transactionRelinkError" not in result

  async def test_surfaces_a_junction_relink_failure_on_the_result_instead_of_throwing(self, session: AsyncSession) -> None:
    """The correction chain stays traceable."""
    s = await seeded(session)
    orig = await original_entry(session, s)
    tx, _ = await anchored_bank_row(session, s, orig)
    await raise_on_update(session, "transaction_voucher_links", "permission denied for table transaction_voucher_links")
    result = await correct_entry(session, s.company_id, s.user_id, orig, BANK_SAFE_LINES)
    assert result["corrected"]["correction_of_id"] == orig
    assert await scalar(session, "SELECT journal_entry_id::text FROM transactions WHERE id = :id", id=tx) == result["corrected"]["id"]
    assert result["transactionRelinkError"] == "permission denied for table transaction_voucher_links"

  async def test_surfaces_a_pointer_relink_failure_the_same_way_and_still_attempts_the_junction_relink(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await original_entry(session, s)
    _, link = await anchored_bank_row(session, s, orig)
    await raise_on_update(session, "transactions", "pointer relink failed")
    result = await correct_entry(session, s.company_id, s.user_id, orig, BANK_SAFE_LINES)
    assert result["transactionRelinkError"] == "pointer relink failed"
    assert await scalar(session, "SELECT journal_entry_id::text FROM transaction_voucher_links WHERE id = :id", id=link) == result["corrected"]["id"]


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


def _backfill_returning(seeded_numbers: list[str]) -> Any:
  async def backfill(session: AsyncSession, company_id: Any, user_id: Any, numbers: list[str]) -> list[str]:
    return seeded_numbers

  return backfill


def _recording(calls: list[Any], real: Any) -> Any:
  async def wrapped(*args: Any, **kwargs: Any) -> Any:
    calls.append(args)
    return await real(*args, **kwargs)

  return wrapped
