"""The postKontantmetodCutoff cases of src/lib/core/bookkeeping/__tests__/kontantmetod-cutoff.test.ts at the previous
pin, against the database: the aggregate pair with its vändning, which post_kontantmetod_cutoff posts until
bookkeeping.delta.27 lands. The test at the pin has no such case (#3440); its writer cases are in
test_kontantmetod_post_carries.py, and this file's cases go when that chunk replaces the writer.

The TS mocked createJournalEntry / reverseEntry and the marker insert; here the real engine posts the verifikat and
the markers are real kontantmetod_cutoff_entries rows. The failure cases wrap the engine functions (delegating until
the call that fails) and refuse the marker INSERT at the session, so the compensating storno runs for real.
"""

from collections.abc import Callable
from typing import Any
from uuid import uuid4

import pytest
from api.bookkeeping import engine
from api.bookkeeping.kontantmetod_cutoff import (
  KONTANTMETOD_CUTOFF_DESCRIPTIONS,
  CutoffPayable,
  CutoffReceivable,
  KontantmetodCutoffMarkerError,
  KontantmetodCutoffPartialError,
  build_cutoff_lines,
  post_kontantmetod_cutoff,
  reverse_lines,
)
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.bookkeeping.test_kontantmetod_collect import Markers, markers
from api.tests.bookkeeping.year_end_fakes import install_year_end_fakes
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  install_year_end_fakes(monkeypatch)


def receivable(**over: Any) -> CutoffReceivable:
  return CutoffReceivable(**{"id": "inv-1", "reference": "F-1", "vat_treatment": "standard_25", "outstanding": 1250, "vat": 250, **over})


def payable(**over: Any) -> CutoffPayable:
  return CutoffPayable(**{"id": "si-1", "reference": "L-1", "outstanding": 1250, "vat": 250, "net_by_account": [{"account": "5410", "amount": 1000}], **over})


class Calls:
  """A spy over an engine function: every call's arguments, delegating to the real one unless `fail` names the
  1-based call that raises instead (or `fail_all`)."""

  def __init__(self, real: Callable[..., Any], fail: dict[int, BaseException] | None = None, fail_all: BaseException | None = None) -> None:
    self.real, self.fail, self.fail_all = real, fail or {}, fail_all
    self.calls: list[tuple[Any, ...]] = []

  async def __call__(self, *args: Any, **kwargs: Any) -> Any:
    self.calls.append(args)
    if self.fail_all is not None:
      raise self.fail_all
    if len(self.calls) in self.fail:
      raise self.fail[len(self.calls)]
    return await self.real(*args, **kwargs)


async def ledger(session: AsyncSession) -> Markers:
  """A company with fiscal years 2026 (fp-1) and 2027 (fp-next) and the accounts the cut-off lines book."""
  m = await markers(session)
  await insert_accounts(session, m.s.company_id, m.s.user_id, "1510", "2618", "3001", "2440", "2648", "5410")
  return m


def spy(monkeypatch: pytest.MonkeyPatch, name: str, **kwargs: Any) -> Calls:
  calls = Calls(getattr(engine, name), **kwargs)
  monkeypatch.setattr(engine, name, calls)
  return calls


def refuse_markers(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, outcomes: list[str | None]) -> None:
  """Queued outcomes for the marker INSERTs, in order: None records the marker, a message refuses it."""
  real = session.execute

  async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
    if "INSERT INTO kontantmetod_cutoff_entries" in str(statement) and outcomes:
      message = outcomes.pop(0)
      if message is not None:
        raise DBAPIError("INSERT", {}, Exception(message))
    return await real(statement, *args, **kwargs)

  monkeypatch.setattr(session, "execute", execute)


async def post(m: Markers, **over: Any) -> Any:
  opts: dict[str, Any] = {
    "fiscal_period_id": str(m.s.fiscal_period_id),
    "next_fiscal_period_id": str(m.fp2),
    "period_end": "2026-12-31",
    "receivables": [receivable()],
    "payables": [],
    "entity_type": "aktiebolag",
    **over,
  }
  return await post_kontantmetod_cutoff(m.session, m.s.company_id, m.s.user_id, **opts)


async def set_next_period(m: Markers, sql: str) -> None:
  # Straight onto the row: the period triggers are not what these cases are about.
  await m.session.execute(text("SET LOCAL session_replication_role = replica"))
  await m.session.execute(text(f"UPDATE fiscal_periods SET {sql} WHERE id = :id"), {"id": m.fp2})
  await m.session.execute(text("SET LOCAL session_replication_role = origin"))


async def marker_rows(m: Markers) -> list[dict[str, Any]]:
  rows = await m.session.execute(
    text("""
      SELECT company_id::text, fiscal_period_id::text, kind, journal_entry_id::text FROM kontantmetod_cutoff_entries
       WHERE company_id = :c ORDER BY created_at, xmin::text::bigint
    """),
    {"c": m.s.company_id},
  )
  return [dict(r) for r in rows.mappings()]


async def entry_row(m: Markers, entry_id: str) -> dict[str, Any]:
  row = await m.session.execute(
    text("SELECT fiscal_period_id::text, entry_date::text, notes, description, status, reverses_id::text FROM journal_entries WHERE id = :id"),
    {"id": entry_id},
  )
  return dict(row.mappings().one())


class TestPostKontantmetodCutoff:
  async def test_posts_the_cut_off_and_its_vandning_carrying_invoice_refs_into_notes(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    m = await ledger(session)
    created = spy(monkeypatch, "create_journal_entry")
    result = await post(m)

    cutoff_id, reversal_id = result.receivable_entry["id"], result.receivable_reversal["id"]
    # Both verifikat are recorded as what they are, anchored to the CLOSED period even though the vändning is dated in
    # the next one.
    fp1 = str(m.s.fiscal_period_id)
    assert await marker_rows(m) == [
      {"company_id": str(m.s.company_id), "fiscal_period_id": fp1, "kind": "receivable", "journal_entry_id": cutoff_id},
      {"company_id": str(m.s.company_id), "fiscal_period_id": fp1, "kind": "receivable_reversal", "journal_entry_id": reversal_id},
    ]
    cutoff_call, reversal_call = created.calls[0][3], created.calls[1][3]
    assert cutoff_call["entry_date"] == "2026-12-31"
    assert "F-1" in cutoff_call["notes"]
    assert reversal_call["entry_date"] == "2027-01-01"
    assert reversal_call["fiscal_period_id"] == str(m.fp2)
    cutoff, reversal = await entry_row(m, cutoff_id), await entry_row(m, reversal_id)
    assert (cutoff["status"], cutoff["fiscal_period_id"], cutoff["entry_date"]) == ("posted", fp1, "2026-12-31")
    assert cutoff["notes"] == "Kundfordringar (1 st): F-1"
    assert (reversal["status"], reversal["fiscal_period_id"], reversal["entry_date"]) == ("posted", str(m.fp2), "2027-01-01")
    assert reversal["notes"] == "Vändning kundfordringar (1 st): F-1"

  async def test_refuses_before_posting_anything_when_the_next_period_does_not_exist(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    m = await ledger(session)
    created = spy(monkeypatch, "create_journal_entry")
    with pytest.raises(ValueError, match="(?i)nästa räkenskapsår"):
      await post(m, next_fiscal_period_id=str(uuid4()))
    # The critical assertion: nothing was posted, so no un-reversed cut-off.
    assert created.calls == []

  async def test_refuses_before_posting_anything_when_the_next_period_is_closed_or_locked(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    m = await ledger(session)
    created = spy(monkeypatch, "create_journal_entry")
    await set_next_period(m, "is_closed = true")
    with pytest.raises(ValueError, match="(?i)stängt eller låst"):
      await post(m)
    assert created.calls == []

    await set_next_period(m, "is_closed = false, locked_at = TIMESTAMPTZ '2027-02-01'")
    with pytest.raises(ValueError, match="(?i)stängt eller låst"):
      await post(m)
    assert created.calls == []

  async def test_refuses_when_the_vandning_date_falls_outside_the_next_period(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    m = await ledger(session)
    created = spy(monkeypatch, "create_journal_entry")
    await set_next_period(m, "period_start = DATE '2027-03-01'")
    with pytest.raises(ValueError, match="(?i)utanför nästa räkenskapsår"):
      await post(m)
    assert created.calls == []

  async def test_refuses_when_an_invoice_carries_moms_on_a_momsfri_treatment(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    # Absorbing it into revenue would balance the verifikat and swallow a real invoicing error.
    m = await ledger(session)
    created = spy(monkeypatch, "create_journal_entry")
    with pytest.raises(ValueError, match="(?i)momsfri momsinställning"):
      await post(m, stray_vat_on_zero_rate=["F-7"])
    assert created.calls == []

  async def test_refuses_when_any_invoice_lacks_a_vat_treatment(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    m = await ledger(session)
    created = spy(monkeypatch, "create_journal_entry")
    with pytest.raises(ValueError, match="(?i)saknar momsinställning"):
      await post(m, unknown_vat_treatment=["F-9"])
    assert created.calls == []

  async def test_refuses_to_post_a_second_cut_off_when_an_earlier_marker_exists(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    m = await ledger(session)
    await m.add("receivable", build_cutoff_lines([receivable()], [], "aktiebolag").receivable_lines)
    created = spy(monkeypatch, "create_journal_entry")
    with pytest.raises(ValueError, match="(?i)delvis eller dubbelt bokförd"):
      await post(m)
    assert created.calls == []

  async def test_resumes_with_the_missing_payable_pair_after_a_prior_receivable_pair_succeeded(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    m = await ledger(session)
    receivable_lines = build_cutoff_lines([receivable()], [], "aktiebolag").receivable_lines
    ar = await m.add("receivable", receivable_lines)
    ar_rev = await m.add("receivable_reversal", reverse_lines(receivable_lines), next_period=True)
    # The fixture numbered its verifikat by hand; the engine continues after them.
    for period in (m.s.fiscal_period_id, m.fp2):
      await session.execute(
        text("INSERT INTO voucher_sequences (company_id, user_id, fiscal_period_id, voucher_series, last_number) VALUES (:c, :u, :p, 'A', 10)"),
        {"c": m.s.company_id, "u": m.s.user_id, "p": period},
      )
    created = spy(monkeypatch, "create_journal_entry")

    result = await post(m, payables=[payable()])

    assert (result.receivable_entry["id"], result.receivable_reversal["id"]) == (ar, ar_rev)
    assert result.payable_entry is not None and result.payable_reversal is not None
    assert {result.payable_entry["id"], result.payable_reversal["id"]}.isdisjoint({ar, ar_rev})
    assert len(created.calls) == 2
    assert created.calls[0][3]["description"] == KONTANTMETOD_CUTOFF_DESCRIPTIONS["payable"]

  async def test_stornoes_the_cut_off_when_its_vandning_fails_leaving_no_inflated_1510(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    # The failure mode the module exists to prevent: a committed cut-off with no vändning inflates 1510/2440
    # permanently and double-books every new-year payment.
    m = await ledger(session)
    spy(monkeypatch, "create_journal_entry", fail={2: RuntimeError("period locked")})
    reversed_ = spy(monkeypatch, "reverse_entry")

    with pytest.raises(KontantmetodCutoffPartialError) as raised:
      await post(m)

    err = raised.value
    assert err.name == "KontantmetodCutoffPartialError"
    cutoff_id = err.posted_ids["receivable_entry_id"]
    storno_id = err.posted_ids["receivable_storno_entry_id"]
    assert set(err.posted_ids) == {"receivable_entry_id", "receivable_storno_entry_id"}
    assert str(err.cause) == "period locked"
    assert reversed_.calls[0][1:] == (m.s.company_id, m.s.user_id, cutoff_id, "2026-12-31")
    storno = await entry_row(m, storno_id)
    assert (storno["reverses_id"], storno["entry_date"], storno["status"]) == (cutoff_id, "2026-12-31", "posted")
    assert (await entry_row(m, cutoff_id))["status"] == "reversed"

  async def test_reports_the_immutable_cut_off_id_when_the_compensating_storno_also_fails(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    m = await ledger(session)
    spy(monkeypatch, "create_journal_entry", fail={2: RuntimeError("period locked")})
    spy(monkeypatch, "reverse_entry", fail_all=RuntimeError("storno failed"))

    with pytest.raises(KontantmetodCutoffPartialError) as raised:
      await post(m)

    assert list(raised.value.posted_ids) == ["receivable_entry_id"]
    assert str(raised.value.cause) == "period locked"

  async def test_stornoes_both_verifikat_when_the_vandning_cannot_be_recorded_as_one(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    # An unmarked vändning is an unexcluded vändning: both verifikat come back out, so the two periods net to zero.
    m = await ledger(session)
    created = spy(monkeypatch, "create_journal_entry")
    reversed_ = spy(monkeypatch, "reverse_entry")
    refuse_markers(monkeypatch, session, [None, "insert or update violates row-level security"])

    with pytest.raises(KontantmetodCutoffPartialError) as raised:
      await post(m)

    err = raised.value
    cutoff_id = err.posted_ids["receivable_entry_id"]
    assert set(err.posted_ids) == {"receivable_entry_id", "receivable_storno_entry_id"}
    assert isinstance(err.cause, KontantmetodCutoffMarkerError)
    assert err.cause.name == "KontantmetodCutoffMarkerError"
    assert str(err) == "Bokslutsavgränsningen för kundfordringar kunde inte märkas och har återförts"
    reversal_id = (
      await session.execute(text("SELECT id::text FROM journal_entries WHERE fiscal_period_id = :p AND reverses_id IS NULL"), {"p": m.fp2})
    ).scalar_one()
    assert [call[3:5] for call in reversed_.calls] == [(reversal_id, "2027-01-01"), (cutoff_id, "2026-12-31")]
    assert len(created.calls) == 2

  async def test_stornoes_the_cut_off_when_the_cut_off_itself_cannot_be_recorded(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    # Same rule one step earlier: a cut-off the finder cannot see would let a second one be staged on top of it.
    m = await ledger(session)
    created = spy(monkeypatch, "create_journal_entry")
    spy(monkeypatch, "reverse_entry")
    refuse_markers(monkeypatch, session, ["connection lost"])

    with pytest.raises(KontantmetodCutoffPartialError) as raised:
      await post(m)

    assert set(raised.value.posted_ids) == {"receivable_entry_id", "receivable_storno_entry_id"}
    assert isinstance(raised.value.cause, KontantmetodCutoffMarkerError)
    assert str(raised.value.cause) == "Bokslutsavgränsningen kunde inte märkas i redovisningen: connection lost"
    # No vändning was ever attempted: the marker gates it.
    assert len(created.calls) == 1

  async def test_reports_the_completed_receivable_pair_when_the_payable_phase_fails(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    m = await ledger(session)
    spy(monkeypatch, "create_journal_entry", fail={3: RuntimeError("payable failed")})

    with pytest.raises(KontantmetodCutoffPartialError) as raised:
      await post(m, payables=[payable()])

    err = raised.value
    assert set(err.posted_ids) == {"receivable_entry_id", "receivable_reversal_entry_id"}
    assert str(err.cause) == "payable failed"
    assert str(err) == "Leverantörsskuldernas bokslutsavgränsning kunde inte slutföras"

  async def test_posts_nothing_at_all_when_there_is_nothing_outstanding(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    m = await ledger(session)
    created = spy(monkeypatch, "create_journal_entry")
    result = await post(m, receivables=[], payables=[])
    assert result.receivable_entry is None
    assert created.calls == []
