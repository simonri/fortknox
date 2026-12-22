"""lib/bookkeeping/__tests__/own-account-detector.test.ts: an own-account transfer is detected by the counterparty IBAN
against the company's cash accounts, never by amount alone.

The IBAN resolution is banking's findPairableCashAccountByIban (still a PortStub). The cases about the detector's own
logic (no IBAN, no match, the 19xx guard, the pair lookup) replace it with the row the TS's queued mock resolved, and
the pair lookup runs against real transactions rows. The #1643 hardening cases test that finder's own filtering (own
IBAN, orphaned, disabled and ambiguous rows): they are written against real cash_accounts / bank_connections rows and
wait for banking (needs_stub).
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.own_account_detector import detect_own_account_transfer
from api.cash_accounts import service as cash_accounts
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

IBAN = "SE9550000000054910000003"
FINDER = "api.cash_accounts.service.find_pairable_cash_account_by_iban"


def make_tx(**overrides: Any) -> dict[str, Any]:
  return {
    "id": str(uuid4()),
    "bank_connection_id": None,
    "date": "2026-06-12",
    "description": "Överföring till EUR-konto",
    "amount": -1000,
    "currency": "SEK",
    "amount_sek": -1000,
    "exchange_rate": None,
    "journal_entry_id": None,
    "cash_account_id": None,
    "counterparty_iban": IBAN,
    **overrides,
  }


def make_cash_row(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "ca-eur",
    "company_id": "company-1",
    "bank_connection_id": None,
    "currency": "EUR",
    "ledger_account": "1932",
    "iban": IBAN,
    "is_primary": False,
    "enabled": True,
    "source": "enable_banking",
    **overrides,
  }


class Finder:
  def __init__(self) -> None:
    self.row: dict[str, Any] | None = None
    self.calls: list[tuple[Any, ...]] = []


@pytest.fixture
def finder(monkeypatch: pytest.MonkeyPatch) -> Finder:
  state = Finder()

  async def find_pairable_cash_account_by_iban(_session: Any, company_id: Any, iban: str, opts: Any = None) -> dict[str, Any] | None:
    state.calls.append((company_id, iban, opts))
    return state.row

  monkeypatch.setattr(cash_accounts, "find_pairable_cash_account_by_iban", find_pairable_cash_account_by_iban)
  return state


async def connection(session: AsyncSession, s: Seeded, status: str = "active") -> UUID:
  return (
    await session.execute(
      text("INSERT INTO bank_connections (company_id, user_id, provider, session_id, status) VALUES (:c, :u, 'seb-se', :sid, :st) RETURNING id"),
      {"c": s.company_id, "u": s.user_id, "sid": str(uuid4()), "st": status},
    )
  ).scalar_one()


async def bank_row(session: AsyncSession, s: Seeded, *, amount: Any, connection_id: UUID | None, on: str = "2026-06-12", currency: str = "EUR") -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO transactions (company_id, user_id, currency, amount, date, description, bank_connection_id, is_ignored, category)
        VALUES (:c, :u, :cur, :amount, :d, 'Överföring', :b, false, 'uncategorized') RETURNING id
      """),
      {"c": s.company_id, "u": s.user_id, "cur": currency, "amount": amount, "d": date.fromisoformat(on), "b": connection_id},
    )
  ).scalar_one()


async def test_returns_null_when_the_transaction_has_no_counterparty_iban(session: AsyncSession, finder: Finder) -> None:
  s = await seed_company(session)
  assert await detect_own_account_transfer(session, s.company_id, make_tx(counterparty_iban=None)) is None
  assert finder.calls == []


async def test_returns_null_when_the_iban_matches_no_cash_account(session: AsyncSession, finder: Finder) -> None:
  s = await seed_company(session)
  assert await detect_own_account_transfer(session, s.company_id, make_tx(counterparty_iban="NORANDOMVALUE")) is None
  assert finder.calls == [(s.company_id, "NORANDOMVALUE", {"excludeCashAccountId": None})]


async def test_matches_the_iban_and_returns_the_counter_ledger_account(session: AsyncSession, finder: Finder) -> None:
  s = await seed_company(session)
  conn = await connection(session, s)
  leg = await bank_row(session, s, amount=90.50, connection_id=conn)
  finder.row = make_cash_row(bank_connection_id=conn)
  result = await detect_own_account_transfer(session, s.company_id, make_tx(amount=-1000))
  assert result is not None
  assert (result["counterLedgerAccount"], result["counterCurrency"], result["pairTransactionId"]) == ("1932", "EUR", str(leg))


async def test_returns_no_pair_when_the_other_leg_is_not_ingested_yet(session: AsyncSession, finder: Finder) -> None:
  s = await seed_company(session)
  finder.row = make_cash_row(bank_connection_id=await connection(session, s))
  result = await detect_own_account_transfer(session, s.company_id, make_tx())
  assert result is not None
  assert result["pairTransactionId"] is None
  assert result["counterLedgerAccount"] == "1932"


async def test_refuses_to_pair_when_the_counter_ledger_is_outside_the_cash_class(session: AsyncSession, finder: Finder) -> None:
  s = await seed_company(session)
  finder.row = make_cash_row(id="ca-bad", currency="SEK", ledger_account="6991", source="manual")
  assert await detect_own_account_transfer(session, s.company_id, make_tx()) is None


async def test_does_not_fall_back_to_an_amount_only_heuristic_when_the_iban_is_empty(session: AsyncSession, finder: Finder) -> None:
  s = await seed_company(session)
  assert await detect_own_account_transfer(session, s.company_id, make_tx(counterparty_iban="")) is None
  assert finder.calls == []


async def test_same_currency_pairs_only_the_exact_opposite_amount(session: AsyncSession, finder: Finder) -> None:
  """Not a TS case: the same-currency branch of the pair lookup (exact opposite amount on the counter connection)."""
  s = await seed_company(session)
  conn = await connection(session, s)
  await bank_row(session, s, amount=999, connection_id=conn, currency="SEK")
  exact = await bank_row(session, s, amount=1000, connection_id=conn, currency="SEK")
  finder.row = make_cash_row(currency="SEK", bank_connection_id=conn)
  result = await detect_own_account_transfer(session, s.company_id, make_tx(amount=-1000))
  assert result is not None and result["pairTransactionId"] == str(exact)


async def test_a_row_the_user_ignored_is_no_pair_candidate(session: AsyncSession, finder: Finder) -> None:
  """Not a TS case: the lookup reads open_bank_rows, which leaves out ignored rows."""
  s = await seed_company(session)
  conn = await connection(session, s)
  leg = await bank_row(session, s, amount=1000, connection_id=conn, currency="SEK")
  await session.execute(text("UPDATE transactions SET is_ignored = true WHERE id = :id"), {"id": leg})
  finder.row = make_cash_row(currency="SEK", bank_connection_id=conn)
  result = await detect_own_account_transfer(session, s.company_id, make_tx(amount=-1000))
  assert result is not None and result["pairTransactionId"] is None


# ── Orphaned-row hardening (#1643): banking's finder over real rows ──────────────────────────────────────────────


async def cash_row(session: AsyncSession, s: Seeded, ledger: str, *, currency: str = "SEK", connection_id: UUID | None = None, enabled: bool = True) -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO cash_accounts (company_id, ledger_account, currency, iban, is_primary, enabled, source, bank_connection_id)
        VALUES (:c, :l, :cur, :iban, false, :en, :src, :b) RETURNING id
      """),
      {
        "c": s.company_id,
        "l": ledger,
        "cur": currency,
        "iban": IBAN,
        "en": enabled,
        "src": "enable_banking" if connection_id else "manual",
        "b": connection_id,
      },
    )
  ).scalar_one()


class TestOrphanedRowHardening:
  @pytest.mark.needs_stub(FINDER)
  async def test_never_pairs_with_the_transaction_own_cash_account(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    own = await cash_row(session, s, "1931", connection_id=await connection(session, s))
    assert await detect_own_account_transfer(session, s.company_id, make_tx(amount=217.04, cash_account_id=str(own))) is None

  @pytest.mark.needs_stub(FINDER)
  async def test_never_pairs_an_own_iban_counterparty_with_the_live_twin_from_the_orphan_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    orphan = await cash_row(session, s, "1931")
    await cash_row(session, s, "1940", connection_id=await connection(session, s))
    assert await detect_own_account_transfer(session, s.company_id, make_tx(amount=217.04, cash_account_id=str(orphan), currency="SEK")) is None

  @pytest.mark.needs_stub(FINDER)
  async def test_never_pairs_the_live_row_with_a_demoted_manual_twin(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    live = await cash_row(session, s, "1940", connection_id=await connection(session, s))
    await cash_row(session, s, "1931")
    assert await detect_own_account_transfer(session, s.company_id, make_tx(amount=217.04, cash_account_id=str(live), currency="SEK")) is None

  @pytest.mark.needs_stub(FINDER)
  async def test_never_pairs_when_two_active_same_currency_rows_share_the_iban(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    conn = await connection(session, s)
    own = await cash_row(session, s, "1930", connection_id=conn)
    await cash_row(session, s, "1931", connection_id=conn)
    assert await detect_own_account_transfer(session, s.company_id, make_tx(amount=217.04, cash_account_id=str(own), currency="SEK")) is None

  @pytest.mark.needs_stub(FINDER)
  async def test_still_pairs_with_a_revoked_held_row_that_has_no_live_twin(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await cash_row(session, s, "1931", connection_id=await connection(session, s, "revoked"))
    result = await detect_own_account_transfer(session, s.company_id, make_tx(amount=217.04))
    assert result is not None and result["counterLedgerAccount"] == "1931"

  @pytest.mark.needs_stub(FINDER)
  async def test_never_pairs_with_a_disabled_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await cash_row(session, s, "1932", currency="EUR", connection_id=await connection(session, s), enabled=False)
    assert await detect_own_account_transfer(session, s.company_id, make_tx()) is None

  @pytest.mark.needs_stub(FINDER)
  async def test_picks_the_actively_connected_row_when_an_orphan_shares_the_iban(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await cash_row(session, s, "1931", connection_id=await connection(session, s, "revoked"))
    await cash_row(session, s, "1940", connection_id=await connection(session, s))
    result = await detect_own_account_transfer(session, s.company_id, make_tx(amount=-500))
    assert result is not None and result["counterLedgerAccount"] == "1940"
