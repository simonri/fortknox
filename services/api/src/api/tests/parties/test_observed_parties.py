"""Ports of the observed-parties tests, ported early by parties.api.01:

- src/lib/parties/__tests__/observed.test.ts (10 cases: 3 + the 7 rhythmFromCadence rows). The TS mocked
  supabase.rpc; here the RPC (api.parties.observed.get_observed_parties_rpc) is replaced the same way.
- tests/pg/observed-parties-rpc.pg.test.ts (9 cases; 8 ported, 1 dropped), against the Python RPC on real Postgres.

The ledger_key parity cases ran the shared fixtures through SQL public.ledger_key() and the TS. Fortknox keys the RPC
with the Python port of the TS (there is no SQL copy), so they pin that the key the RPC groups on is the shared
fixtures' expected key, NULL included. "Preserves complete results across … limits" compared the optimised RPC with
the migration's original query text; the original needs SQL ledger_key, so the case pins the same inputs by their
documented outcome instead: the clamped limit (NULL is 200, below 1 is 1, above 1000 is 1000) cuts the one complete
ranking, the window drops earlier vouchers, and the synthetic/boundary rows carry the expected numbers.

Dropped: "retains invoker security and the authenticated/service grants" asserted pg_proc grants; the RPC is a Python
service and there are no Postgres roles or grants (PLAN 4.1 step 4).
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.parties import observed as observed_module
from api.parties.ledger_key import ledger_key
from api.parties.observed import get_observed_parties, get_observed_parties_rpc, rhythm_from_cadence
from api.parties.rpc import RpcError
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_posted_journal_entry, insert_transaction, seed_company
from api.tests.parties.test_ledger_key_and_names import LEDGER_KEY_CASES
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def obs_row(**over: Any) -> dict[str, Any]:
  return {
    "key": "beijer byggmaterial",
    "name": "Levfakt Beijer Byggmaterial AB (2089)",
    "variants": ["Levfakt Beijer Byggmaterial AB (2089)"],
    "variant_count": 1,
    "occurrences": 12,
    "expense_sek": 48000,
    "revenue_sek": 0,
    "first_seen": "2026-01-05",
    "last_seen": "2026-06-09",
    "cadence_days": 14,
    "dominant_account_number": "4000",
    "dominant_account_share": 0.9,
    "dominant_account_count": 11,
    "dominant_account_total": 12,
    **over,
  }


class TestGetObservedParties:
  async def test_calls_the_rpc_with_company_window_and_limit_and_classifies_each_row(self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> None:
    calls: list[tuple[Any, ...]] = []

    async def rpc(_s: Any, company_id: Any, from_date: Any, limit: Any) -> Any:
      calls.append((company_id, from_date, limit))
      return [obs_row(), obs_row(key="inköp av varor", name="Inköp av varor", dominant_account_number="4010")]

    monkeypatch.setattr(observed_module, "get_observed_parties_rpc", rpc)
    out = await get_observed_parties(session, "co-1", from_date="2025-09-01", limit=50)
    assert calls == [("co-1", "2025-09-01", 50)]
    assert [(p["key"], p["label"], p["rhythm"]) for p in out] == [("beijer byggmaterial", "party", "irregular"), ("inköp av varor", "category", "irregular")]

  async def test_filters_to_the_requested_labels(self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> None:
    async def rpc(*_args: Any) -> Any:
      return [obs_row(), obs_row(key="löneutbetalning anställd 3", name="Löneutbetalning", dominant_account_number="7210")]

    monkeypatch.setattr(observed_module, "get_observed_parties_rpc", rpc)
    out = await get_observed_parties(session, "co-1", labels=["party"])
    assert [p["key"] for p in out] == ["beijer byggmaterial"]

  async def test_surfaces_rpc_errors_and_tolerates_a_null_payload(self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> None:
    async def failing(*_args: Any) -> Any:
      raise RpcError("boom")

    monkeypatch.setattr(observed_module, "get_observed_parties_rpc", failing)
    with pytest.raises(RuntimeError, match="get_observed_parties failed: boom"):
      await get_observed_parties(session, "co-1")

    async def empty(*_args: Any) -> Any:
      return None

    monkeypatch.setattr(observed_module, "get_observed_parties_rpc", empty)
    assert await get_observed_parties(session, "co-1") == []


@pytest.mark.parametrize(
  ("days", "expected"),
  [(None, None), (7, "weekly"), (30, "monthly"), (91, "quarterly"), (365, "yearly"), (2, "irregular"), (180, "irregular")],
)
async def test_rhythm_from_cadence(days: int | None, expected: str | None) -> None:
  assert rhythm_from_cadence(days) == expected


class TestLedgerKeyParity:
  async def test_mirrors_lib_parties_ledger_key_ts_on_the_shared_fixtures(self) -> None:
    for raw, expected in LEDGER_KEY_CASES:
      assert ledger_key(raw) == expected, raw

  async def test_treats_null_as_an_empty_key(self) -> None:
    assert ledger_key(None) == ""


def expense(account: str, amount: Any) -> list[Line]:
  return [Line(account, debit_amount=Decimal(str(amount))), Line("2440", credit_amount=Decimal(str(amount)))]


class _Voucher:
  """insertPostedJournalEntry with the next A-series number."""

  def __init__(self, session: AsyncSession, seeded: Seeded) -> None:
    self.session, self.seeded, self.n = session, seeded, 0

  async def __call__(self, description: str, lines: list[Line], *, entry_date: date = date(2026, 6, 1), source_type: str = "import") -> UUID:
    self.n += 1
    return await insert_posted_journal_entry(
      self.session, self.seeded, voucher_number=self.n, description=description, lines=lines, entry_date=entry_date, source_type=source_type
    )


async def observed(session: AsyncSession, s: Seeded, from_date: str | None = None) -> list[dict[str, Any]]:
  async with as_user(session, s.user_id, s.company_id):
    return await get_observed_parties_rpc(session, s.company_id, from_date, 200)


def _clamp(limit: int | None) -> int:
  return max(1, min(200 if limit is None else limit, 1000))


class TestGetObservedPartiesPg:
  async def test_preserves_complete_results_across_variants_same_day_recurrence_account_ties_rounding_and_limits(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    voucher = _Voucher(session, s)
    for i in range(12):
      await voucher(
        f"Levfakt Synthetic Services AB ({10000 + i})",
        [
          Line("4000", debit_amount=Decimal("0.49")),
          Line("4010", debit_amount=Decimal("0.49")),
          Line("8310", credit_amount=Decimal("0.01")),
          Line("2440", credit_amount=Decimal("0.97")),
        ],
        entry_date=date(2026, 1, 1 + (i // 2) * 2),
      )
    for description in ("Levfakt Alpha AB", "Levfakt Alpha AB", "Levfakt Beta AB", "Levfakt Beta AB"):
      await voucher(description, expense("6542", "12.25"), entry_date=date(2026, 2, 1))
    await voucher("   ", expense("4000", 500))
    await voucher("1234567890", expense("4000", 500))
    await voucher("Excluded VAT", expense("4000", 500), source_type="vat_settlement")
    await voucher("Excluded balance", expense("1930", 500))
    await voucher(
      "Result boundaries",
      [
        Line("3000", credit_amount=1),
        Line("3999", credit_amount=1),
        Line("4000", debit_amount=2),
        Line("7999", debit_amount=2),
        Line("8000", credit_amount=1),
        Line("8999", credit_amount=1),
      ],
    )

    async with as_user(session, s.user_id, s.company_id):
      for from_date in (None, "2026-01-05", "2027-01-01"):
        complete = await get_observed_parties_rpc(session, s.company_id, from_date, 1000)
        for limit in (None, -1, 0, 1, 2, 200, 1000, 5000):
          assert await get_observed_parties_rpc(session, s.company_id, from_date, limit) == complete[: _clamp(limit)], f"{from_date}/{limit}"
      windowed = await get_observed_parties_rpc(session, s.company_id, "2026-01-05", 200)
      assert next(r for r in windowed if r["key"] == "synthetic services")["occurrences"] == 8
      assert await get_observed_parties_rpc(session, s.company_id, "2027-01-01", 200) == []
      rows = await get_observed_parties_rpc(session, s.company_id, None, 200)
    keys = [r["key"] for r in rows]
    assert "excluded vat" not in keys and "excluded balance" not in keys and "" not in keys
    synthetic = next(r for r in rows if r["key"] == "synthetic services")
    assert {k: synthetic[k] for k in ("occurrences", "variant_count", "cadence_days", "expense_sek", "dominant_account_number")} == {
      "occurrences": 12,
      "variant_count": 12,
      "cadence_days": 2,
      "expense_sek": 12,
      "dominant_account_number": "4000",
    }
    assert (synthetic["dominant_account_count"], synthetic["dominant_account_total"], synthetic["dominant_account_share"]) == (12, 36, 0.34)
    assert len(synthetic["variants"]) == 8
    boundaries = next(r for r in rows if r["key"] == "result boundaries")
    assert {k: boundaries[k] for k in ("expense_sek", "revenue_sek", "dominant_account_number", "dominant_account_count", "dominant_account_total")} == {
      "expense_sek": 4,
      "revenue_sek": 2,
      "dominant_account_number": "3000",
      "dominant_account_count": 1,
      "dominant_account_total": 6,
    }
    assert boundaries["dominant_account_share"] == 0.25

  async def test_groups_posted_vouchers_by_ledger_key_sums_expense_sek_and_reports_cadence_and_dominant_account(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    voucher = _Voucher(session, s)
    await voucher("Levfakt BEIJER BYGGMATERIAL AB (2089)", expense("4000", 1000), entry_date=date(2026, 1, 10))
    await voucher("Levfakt Beijer Byggmaterial AB, 097 (1001)", expense("4000", 2000), entry_date=date(2026, 2, 9))
    await voucher("Levfakt Beijer Byggmaterial AB (2089)", expense("4010", 500), entry_date=date(2026, 3, 11))
    await voucher("Inköp av varor", expense("4010", 300), entry_date=date(2026, 3, 15))

    rows = await observed(session, s)
    beijer = next(r for r in rows if r["key"] == "beijer byggmaterial")
    assert (beijer["occurrences"], beijer["variant_count"], beijer["expense_sek"], beijer["revenue_sek"]) == (3, 3, 3500, 0)
    assert beijer["cadence_days"] == 30
    assert beijer["dominant_account_number"] == "4000"
    # Laplace: (2+1)/(3+2)
    assert beijer["dominant_account_share"] == 0.6
    assert any(r["key"] == "inköp av varor" for r in rows)
    # Sorted by money, so Beijer comes first.
    assert rows[0]["key"] == "beijer byggmaterial"

  async def test_counts_revenue_on_3xxx_credits_and_skips_pure_balance_sheet_vouchers(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    voucher = _Voucher(session, s)
    await voucher(
      "Kundfaktura Acme Konsult AB",
      [Line("1510", debit_amount=12500), Line("3011", credit_amount=10000), Line("2611", credit_amount=2500)],
      entry_date=date(2026, 4, 1),
    )
    await voucher("Överföring till sparkonto", [Line("1940", debit_amount=5000), Line("1930", credit_amount=5000)], entry_date=date(2026, 4, 2))
    rows = await observed(session, s)
    assert [r["key"] for r in rows] == ["kundfaktura acme konsult"]
    assert rows[0]["revenue_sek"] == 10000

  async def test_excludes_storno_opening_balance_year_end_and_vat_settlement_vouchers_and_honours_the_window(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    previous = await session.scalar(
      text("""
        INSERT INTO fiscal_periods (user_id, company_id, name, period_start, period_end) VALUES (:u, :c, 'FY 2025', '2025-01-01', '2025-12-31')
        RETURNING id
      """),
      {"u": s.user_id, "c": s.company_id},
    )
    await insert_posted_journal_entry(
      session,
      Seeded(s.user_id, s.company_id, previous),
      voucher_number=1,
      description="Telia Sverige AB",
      lines=expense("6212", 100),
      entry_date=date(2025, 6, 1),
      source_type="import",
    )
    voucher = _Voucher(session, s)
    await voucher("Telia Sverige AB", expense("6212", 100), entry_date=date(2026, 6, 1))
    await voucher("Telia Sverige AB", expense("6212", 100), entry_date=date(2026, 6, 2), source_type="storno")
    await voucher("Ingående balans", expense("4000", 100), entry_date=date(2026, 1, 1), source_type="opening_balance")
    await voucher("Årets resultat", expense("8999", 100), entry_date=date(2026, 12, 31), source_type="year_end")

    every = await observed(session, s)
    assert next(r for r in every if r["key"] == "telia sverige")["occurrences"] == 2
    assert not any(r["key"] in ("ingående balans", "årets resultat") for r in every)
    windowed = await observed(session, s, "2026-01-01")
    assert next(r for r in windowed if r["key"] == "telia sverige")["occurrences"] == 1

  async def test_leaves_vouchers_that_carry_a_bank_merchant_name_to_the_bank_keyed_rpc(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    voucher = _Voucher(session, s)
    with_bank = await voucher("Loopia AB", [Line("6542", debit_amount=99), Line("1930", credit_amount=99)], entry_date=date(2026, 5, 1))
    await voucher("Loopia AB", expense("6542", 99), entry_date=date(2026, 5, 2))
    tx = await insert_transaction(
      session, s.company_id, s.user_id, journal_entry_id=with_bank, description="LOOPIA AB", amount=-99, transaction_date=date(2026, 5, 1)
    )
    await session.execute(text("UPDATE transactions SET merchant_name = 'LOOPIA AB' WHERE id = :id"), {"id": tx})
    loopia = next(r for r in await observed(session, s) if r["key"] == "loopia")
    assert loopia["occurrences"] == 1

  async def test_does_not_leak_across_companies_and_returns_empty_for_an_empty_company(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    await _Voucher(session, a)("Levfakt Dahls Bageri AB (167)", expense("4000", 100))
    assert await observed(session, b) == []
    # A member of company b asking for company a's rows sees nothing (Accounted's RLS).
    async with as_user(session, b.user_id, b.company_id):
      assert await get_observed_parties_rpc(session, a.company_id, None, 200) == []
