"""Port of src/lib/bookkeeping/__tests__/opening-balance-replacement.test.ts (4 cases): replaceOpeningBalanceEntry, the
engine side of the atomic IB replacement.

commit_opening_balance_replacement is import_export's RPC (a PortStub until import_export lands); it is replaced as the
TS mocked supabase.rpc. On success the fake posts a new IB voucher and its storno for real, so the engine's refresh of
the three entries and its events run against the database.
"""

from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import engine, journal_rpc
from api.bookkeeping.service import AccountsNotInChartError, BookkeepingDatabaseError, JournalEntryNotBalancedError
from api.sie import service as sie
from api.tests.bookkeeping.engine_api05 import Emitted, record_events, seeded
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> Emitted:
  return record_events(monkeypatch)


def replacement_input(s: Seeded, lines: list[dict[str, Any]] | None = None) -> dict[str, Any]:
  return {
    "fiscal_period_id": str(s.fiscal_period_id),
    "entry_date": "2026-01-01",
    "description": "Replacement opening balance",
    "source_type": "opening_balance",
    "voucher_series": "A",
    "lines": lines
    or [
      {"account_number": "1930", "debit_amount": 150, "credit_amount": 0},
      {"account_number": "2010", "debit_amount": 0, "credit_amount": 150},
    ],
  }


class Rpc:
  def __init__(self, *, error: tuple[str, str] | None = None) -> None:
    self.error = error
    self.calls: list[dict[str, Any]] = []

  async def __call__(
    self,
    session: AsyncSession,
    company_id: Any,
    period_id: str,
    expected_old_entry_id: str,
    user_id: Any,
    entry_date: str,
    description: str,
    voucher_series: str,
    lines: list[dict[str, Any]],
  ) -> list[dict[str, Any]]:
    self.calls.append(
      {
        "company_id": str(company_id),
        "period_id": period_id,
        "expected_old_entry_id": expected_old_entry_id,
        "user_id": str(user_id),
        "entry_date": entry_date,
        "voucher_series": voucher_series,
        "lines": lines,
      }
    )
    if self.error is not None:
      raise journal_rpc.RpcError(self.error[1], self.error[0])
    s = Seeded(UUID(str(user_id)), UUID(str(company_id)), UUID(period_id))
    new = await insert_posted_journal_entry(
      session, s, voucher_number=2, source_type="opening_balance", lines=(Line("1930", debit_amount=150), Line("2010", credit_amount=150))
    )
    storno = await insert_posted_journal_entry(
      session, s, voucher_number=3, source_type="storno", lines=(Line("1930", credit_amount=100), Line("2010", debit_amount=100))
    )
    return [{"new_entry_id": new, "storno_entry_id": storno, "new_voucher_number": 2, "storno_voucher_number": 3}]


async def test_passes_resolved_lines_to_the_atomic_rpc_and_emits_committed_and_reversed_events(
  session: AsyncSession, monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
  s = await seeded(session, "1930", "2010")
  old = await insert_posted_journal_entry(
    session, s, voucher_number=1, source_type="opening_balance", lines=(Line("1930", debit_amount=100), Line("2010", credit_amount=100))
  )
  rpc = Rpc()
  monkeypatch.setattr(sie, "commit_opening_balance_replacement", rpc)

  result = await engine.replace_opening_balance_entry(session, s.company_id, s.user_id, str(old), replacement_input(s))

  assert (result["newVoucherNumber"], result["stornoVoucherNumber"]) == (2, 3)
  assert set(result) == {"newEntryId", "stornoEntryId", "newVoucherNumber", "stornoVoucherNumber"}
  call = rpc.calls[0]
  assert (call["company_id"], call["period_id"], call["expected_old_entry_id"], call["user_id"], call["entry_date"], call["voucher_series"]) == (
    str(s.company_id),
    str(s.fiscal_period_id),
    str(old),
    str(s.user_id),
    "2026-01-01",
    "A",
  )
  ids = {
    row[1]: row[0]
    for row in (await session.execute(text("SELECT id::text, account_number FROM chart_of_accounts WHERE company_id = :c"), {"c": s.company_id})).all()
  }
  assert [(l["account_number"], l["account_id"], l["debit_amount"], l["credit_amount"]) for l in call["lines"]] == [
    ("1930", ids["1930"], 150, 0),
    ("2010", ids["2010"], 0, 150),
  ]
  assert [kind for kind, _ in emitted.events] == ["journal_entry.committed", "journal_entry.committed", "journal_entry.reversed"]
  reversed_ = emitted.of("journal_entry.reversed")[0]
  assert (reversed_.original_entry["id"], reversed_.reversal_entry["id"]) == (str(old), result["stornoEntryId"])


async def test_rejects_an_unbalanced_replacement_before_calling_the_rpc(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  s = await seeded(session, "1930", "2010")
  rpc = Rpc()
  monkeypatch.setattr(sie, "commit_opening_balance_replacement", rpc)
  lines = [{"account_number": "1930", "debit_amount": 150, "credit_amount": 0}, {"account_number": "2010", "debit_amount": 0, "credit_amount": 149}]
  with pytest.raises(JournalEntryNotBalancedError):
    await engine.replace_opening_balance_entry(session, s.company_id, s.user_id, "old-entry", replacement_input(s, lines))
  assert rpc.calls == []


async def test_rejects_lines_whose_accounts_are_absent_from_the_chart(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  s = await seeded(session)
  rpc = Rpc()
  monkeypatch.setattr(sie, "commit_opening_balance_replacement", rpc)
  with pytest.raises(AccountsNotInChartError):
    await engine.replace_opening_balance_entry(session, s.company_id, s.user_id, "old-entry", replacement_input(s))
  assert rpc.calls == []


async def test_surfaces_an_atomic_rpc_failure_without_attempting_a_partial_journal_write(
  session: AsyncSession, monkeypatch: pytest.MonkeyPatch, emitted: Emitted
) -> None:
  s = await seeded(session, "1930", "2010")
  rpc = Rpc(error=("40001", "Opening balance changed concurrently"))
  monkeypatch.setattr(sie, "commit_opening_balance_replacement", rpc)
  refreshed: list[Any] = []

  async def refresh(*args: Any) -> list[Any]:
    refreshed.append(args)
    return []

  monkeypatch.setattr(engine, "_entries_by_ids", refresh)
  with pytest.raises(BookkeepingDatabaseError) as raised:
    await engine.replace_opening_balance_entry(session, s.company_id, s.user_id, "old-entry", replacement_input(s))
  assert raised.value.operation == "replace_opening_balance"
  assert len(rpc.calls) == 1
  assert refreshed == []
  assert emitted.events == []
  assert await session.scalar(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": s.company_id}) == 0
