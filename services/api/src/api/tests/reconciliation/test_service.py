"""src/lib/reconciliation/__tests__/service.test.ts (api.reconciliation.accounts, re-exported from the service). The
cash accounts, bank connections, transactions and sign-offs the TS queued are real rows; the three engines the TS
mocked (the skattekonto status, the bank getReconciliationStatus, the manual adapter) are replaced with the results the
TS queued. cash_accounts.source has no 'file' value in the schema (cash_accounts_source_check), so the file-imported
case gets it on the account read's answer, as the TS fixture had it.

The cases on what reconciliation.delta.05 brings (service.ts: the balance check, no_bank_rows, the keeper of a
reconnect duplicate) are behind_pin on it. They fake the balance check as
api.reconciliation.bank_balance_check.check_bank_balance (reconciliation.api.05), called through its module."""

import importlib
import importlib.util
import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.reconciliation import bank_reconciliation as bank
from api.reconciliation import db, manual_reconciliation, signoff_store
from api.reconciliation import skattekonto_reconciliation as skattekonto
from api.reconciliation.accounts import get_account_status, list_reconciliation_accounts
from api.reconciliation.schemas import ParsedAccountKey, bank_account_key, parse_account_key
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.port_manifest import behind_pin
from api.tests.reconciliation.conftest import Recorder
from api.tests.reconciliation.rows import bank_lines, entry, failing_statements
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ID_A = "11111111-1111-4111-8111-111111111111"
ID_B = "22222222-2222-4222-8222-222222222222"
ID_C = "33333333-3333-4333-8333-333333333333"
CONN = "c0000000-0000-4000-8000-000000000001"

BALANCE_CHECK = "api.reconciliation.bank_balance_check"


def at_pin(reason: str) -> pytest.MarkDecorator:
  return behind_pin("files", "src/lib/reconciliation/service.ts", reason)


def bank_status(**overrides: Any) -> dict[str, Any]:
  return {
    "currency": "SEK",
    "bank_transaction_total": 100,
    "ignored_transaction_total": 0,
    "ignored_transaction_count": 0,
    "gl_1930_balance": 100,
    "gl_1930_period_movement": 100,
    "gl_1930_opening_balance": 0,
    "gl_1930_correction_adjustment": 0,
    "difference": 0,
    "is_reconciled": True,
    "matched_count": 3,
    "unmatched_transaction_count": 0,
    "unmatched_transaction_total": 0,
    "unmatched_gl_line_count": 0,
    "unmatched_gl_line_total": 0,
    "unexplained_difference": 0,
    "unconvertible_gl_line_count": 0,
    "not_reconcilable_reason": None,
    **overrides,
  }


def skv_status(**overrides: Any) -> dict[str, Any]:
  return {
    "account_key": "skattekonto",
    "kind": "skattekonto",
    "account_number": "1630",
    "currency": "SEK",
    "as_of": "2026-08-20T04:00:00.000Z",
    "stale": False,
    "is_reconciled": True,
    "unexplained_difference": 0,
    "counts": {"proposed": 0, "unmatched_external": 0, "unmatched_ledger": 0, "matched": 1, "ignored": 0},
    "skattekonto": {"fetched_at": "2026-08-20T04:00:00.000Z"},
    **overrides,
  }


@dataclass
class SkvResult:
  """getSkattekontoReconciliationStatus's answer as the TS mock gave it: the status alone."""

  status: dict[str, Any]

  def as_dict(self) -> dict[str, Any]:
    return dict(self.status)


class Mocks:
  def __init__(self) -> None:
    self.skattekonto = Recorder(None)
    self.bank = Recorder(bank_status())
    self.list_manual = Recorder([])
    self.manual_status = Recorder(None)
    self.balance_check = Recorder({"check": None, "refusal": "NO_BANK_BALANCE"})

  def skv(self, status: dict[str, Any] | None) -> None:
    self.skattekonto.result = SkvResult(status) if status is not None else None


@pytest.fixture
def mocks(monkeypatch: pytest.MonkeyPatch) -> Mocks:
  m = Mocks()
  monkeypatch.setattr(skattekonto, "get_skattekonto_reconciliation_status", m.skattekonto)
  monkeypatch.setattr(bank, "get_reconciliation_status", m.bank)
  monkeypatch.setattr(manual_reconciliation, "list_manual_accounts", m.list_manual)
  monkeypatch.setattr(manual_reconciliation, "get_manual_reconciliation_status", m.manual_status)
  if importlib.util.find_spec(BALANCE_CHECK) is not None:
    monkeypatch.setattr(importlib.import_module(BALANCE_CHECK), "check_bank_balance", m.balance_check)
  return m


async def connection(session: AsyncSession, s: Seeded, bank_name: str, last_synced_at: str | None = None) -> None:
  await session.execute(
    text("""
      INSERT INTO bank_connections (id, user_id, company_id, bank_name, status, last_synced_at)
      VALUES (:id, :u, :c, :name, 'active', CAST(CAST(:synced AS text) AS timestamptz))
    """),
    {"id": UUID(CONN), "u": s.user_id, "c": s.company_id, "name": bank_name, "synced": last_synced_at},
  )


async def cash(
  session: AsyncSession,
  s: Seeded,
  account_id: str,
  *,
  ledger_account: str = "1930",
  is_primary: bool = False,
  iban: str | None = None,
  currency: str = "SEK",
  connected: bool = True,
  created_at: str = "2026-08-01T00:00:00Z",
  balance: Decimal | float | None = None,
  available_balance: float | None = None,
  balance_updated_at: str | None = None,
  balance_reference: dict[str, Any] | None = None,
) -> None:
  """cashAccount(id, overrides): a PSD2 account on connection conn-1 unless `connected` is False."""
  await session.execute(
    text("""
      INSERT INTO cash_accounts (id, company_id, name, ledger_account, currency, iban, enabled, is_primary, source, bank_connection_id,
                                 created_at, balance, available_balance, balance_updated_at, balance_reference)
      VALUES (:id, :c, :name, :ledger, :cur, :iban, true, :primary, :source, :conn, CAST(CAST(:created AS text) AS timestamptz), :bal, :avail,
              CAST(CAST(:bal_at AS text) AS timestamptz), CAST(:reference AS jsonb))
    """),
    {
      "id": UUID(account_id),
      "c": s.company_id,
      "name": f"Konto {account_id[:2]}",
      "ledger": ledger_account,
      "cur": currency,
      "iban": iban,
      "primary": is_primary,
      "source": "enable_banking" if connected else "manual",
      "conn": UUID(CONN) if connected else None,
      "created": created_at,
      "bal": balance,
      "avail": available_balance,
      "bal_at": balance_updated_at,
      "reference": None if balance_reference is None else json.dumps(balance_reference),
    },
  )


async def newest_transaction(session: AsyncSession, s: Seeded, account_id: str, created_at: str) -> None:
  """latestBankSyncAt's read: the account's newest transaction, created at `created_at`."""
  await session.execute(
    text("""
      INSERT INTO transactions (company_id, user_id, cash_account_id, currency, amount, date, description, category, created_at)
      VALUES (:c, :u, :a, 'SEK', 1, DATE '2026-08-01', 'Rad', 'uncategorized', CAST(CAST(:at AS text) AS timestamptz))
    """),
    {"c": s.company_id, "u": s.user_id, "a": UUID(account_id), "at": created_at},
  )


async def signoff(session: AsyncSession, s: Seeded, account_key: str, through_date: str, external_balance: int | None = None) -> None:
  await signoff_store.insert_signoff(
    session,
    s.company_id,
    {
      "account_key": account_key,
      "through_date": through_date,
      "external_balance": external_balance,
      "ledger_balance": external_balance,
      "unexplained_difference": 0 if external_balance is not None else None,
      "note": "Enligt engagemangsbesked",
      "signed_by": str(s.user_id),
    },
  )


def subset(actual: dict[str, Any], expected: dict[str, Any]) -> None:
  """toMatchObject: every expected key, recursively."""
  for key, value in expected.items():
    if isinstance(value, dict):
      subset(actual[key], value)
    else:
      assert actual[key] == value, key


class TestAccountKeys:
  async def test_parses_the_three_kinds_and_rejects_anything_else(self) -> None:
    assert parse_account_key(bank_account_key(ID_A)) == ParsedAccountKey("bank", cash_account_id=ID_A)
    assert parse_account_key("skattekonto") == ParsedAccountKey("skattekonto")
    assert parse_account_key("manual:1910") == ParsedAccountKey("manual", account_number="1910")
    assert parse_account_key("bank:not-a-uuid") is None
    assert parse_account_key("1930") is None
    assert parse_account_key("") is None


class TestListReconciliationAccounts:
  async def test_appends_the_manual_accounts_after_the_fed_ones_excluding_the_accounts_the_feeds_own(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    await connection(session, tenant, "Okänd bank")
    await cash(session, tenant, ID_A, is_primary=True)
    await cash(session, tenant, ID_C, ledger_account="1931", iban="SE2")
    await signoff(session, tenant, "manual:2440", "2026-06-30")
    mocks.skv(skv_status())
    mocks.list_manual.result = [
      {"account_key": "manual:1510", "kind": "manual", "account_number": "1510", "name": "Kundfordringar"},
      # The skattekonto's own account: the skattekonto row owns it.
      {"account_key": "manual:1630", "kind": "manual", "account_number": "1630", "name": "Skattekonto"},
      {"account_key": "manual:2440", "kind": "manual", "account_number": "2440", "name": "Leverantörsskulder"},
    ]

    listed = await list_reconciliation_accounts(
      session, tenant.company_id, today="2026-08-20", window_from="2026-01-01", window_to="2026-07-31", with_status=False
    )

    assert [a["account_key"] for a in listed] == [bank_account_key(ID_A), bank_account_key(ID_C), "skattekonto", "manual:1510", "manual:2440"]
    _, opts = mocks.list_manual.calls[0]
    assert opts["as_of"] == "2026-07-31"
    assert sorted(opts["exclude"]) == ["1930", "1931"]
    assert opts["with_status"] is False
    assert "manual:2440" in opts["signoffs"]

  async def test_keeps_the_fed_accounts_when_the_manual_read_fails(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    await connection(session, tenant, "Okänd bank")
    await cash(session, tenant, ID_A, is_primary=True)
    mocks.list_manual.result = RuntimeError("trial balance down")
    listed = await list_reconciliation_accounts(session, tenant.company_id, today="2026-08-20", with_status=False)
    assert [a["account_key"] for a in listed] == [bank_account_key(ID_A)]

  async def test_lists_enabled_cash_accounts_folds_reconnect_duplicates_by_iban_and_appends_the_skattekonto_when_configured(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    await connection(session, tenant, "Swedbank")
    await cash(session, tenant, ID_A, is_primary=True, iban="SE1", created_at="2026-06-01T00:00:00Z")
    # cash_accounts_company_id_ledger_account_key allows one account per ledger account, so the reconnect duplicate
    # sits on 1932 (the TS fixture had it on 1930 as well) and the third account on 1933, keeping the TS's order.
    await cash(session, tenant, ID_B, ledger_account="1932", iban="SE1", created_at="2026-08-10T00:00:00Z")
    await cash(session, tenant, ID_C, ledger_account="1933", iban="SE2")
    # latestBankSyncAt per account (with_status=False skips the bank status).
    await newest_transaction(session, tenant, ID_A, "2026-08-19T06:00:00Z")
    await newest_transaction(session, tenant, ID_B, "2026-06-01T06:00:00Z")
    mocks.skv(skv_status(is_reconciled=False, counts={"proposed": 2, "unmatched_external": 3, "unmatched_ledger": 1, "matched": 41, "ignored": 0}))
    # The connection itself has never synced, so each account goes by its newest transaction; ID_C has none.

    listed = await list_reconciliation_accounts(session, tenant.company_id, today="2026-08-20", with_status=False)

    assert [a["account_key"] for a in listed] == [bank_account_key(ID_A), bank_account_key(ID_B), bank_account_key(ID_C), "skattekonto"]
    by_key = {a["account_key"]: a for a in listed}
    # The duplicate the account does not stand on is marked, never dropped.
    assert by_key[bank_account_key(ID_B)]["superseded_by"] == bank_account_key(ID_A)
    assert by_key[bank_account_key(ID_A)]["superseded_by"] is None
    assert by_key[bank_account_key(ID_C)]["superseded_by"] is None
    # The connection's bank name resolves to the committed brand icon.
    assert by_key[bank_account_key(ID_A)]["logo_url"] == "/logos/banks/swedbank.png"
    # Sync age drives staleness (7 days).
    subset(by_key[bank_account_key(ID_A)]["source"], {"type": "psd2", "stale": False})
    assert by_key[bank_account_key(ID_B)]["source"]["stale"] is True
    subset(by_key[bank_account_key(ID_C)]["source"], {"synced_at": None, "stale": True})
    assert by_key[bank_account_key(ID_A)]["status"] is None
    # Skattekonto row carries no logo (Skatteverket's API terms) and the open counts.
    subset(
      by_key["skattekonto"],
      {
        "logo_url": None,
        "source": {"type": "skatteverket_api", "stale": False},
        "status": {"state": "open", "open_counts": {"proposed": 2, "unmatched_external": 3, "unmatched_ledger": 1}},
      },
    )

  @pytest.mark.parametrize(
    ("ledgers", "expected"),
    [
      # The row whose ledger carries posted lines, over the primary.
      pytest.param(("1931",), [bank_account_key(ID_B), None], id="keeps the row whose ledger carries posted lines", marks=at_pin("supersededTwins")),
      pytest.param(("1930", "1931"), [None, None], id="folds nothing for an account split over two ledgers", marks=at_pin("supersededTwins")),
    ],
  )
  async def test_a_reconnect_duplicate_pick_keeper(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks, ledgers: tuple[str, ...], expected: list[str | None]
  ) -> None:
    await self.twins(session, tenant)
    for number, ledger in enumerate(ledgers, 1):
      await entry(session, tenant, number, bank_lines(100, ledger))
    assert await self.superseded_by(session, tenant) == expected

  @at_pin("supersededTwins")
  async def test_a_reconnect_duplicate_folds_nothing_when_the_ledger_read_fails(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    await self.twins(session, tenant)
    async with failing_statements(session, "journal_entry_lines", "timeout", "57014"):
      assert await self.superseded_by(session, tenant) == [None, None]

  async def twins(self, session: AsyncSession, s: Seeded) -> None:
    await connection(session, s, "Okänd bank")
    await cash(session, s, ID_A, is_primary=True, iban="SE1")
    await cash(session, s, ID_B, ledger_account="1931", iban="SE1")

  async def superseded_by(self, session: AsyncSession, s: Seeded) -> list[str | None]:
    listed = await list_reconciliation_accounts(session, s.company_id, today="2026-08-20", with_status=False)
    assert [a["account_key"] for a in listed] == [bank_account_key(ID_A), bank_account_key(ID_B)]
    return [a["superseded_by"] for a in listed]

  async def test_carries_each_account_outside_balance_the_bank_reported_balance_and_the_skatteverket_saldo(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    await connection(session, tenant, "Okänd bank")
    await cash(session, tenant, ID_A, is_primary=True, balance=Decimal("36053.97"), balance_updated_at="2026-10-04T06:00:00Z")
    await cash(session, tenant, ID_C, ledger_account="1931")
    mocks.skv(
      skv_status(
        as_of="2026-10-04T18:20:00.000Z",
        external_balance=265,
        skattekonto={"saldo_skatteverket": 265, "fetched_at": "2026-10-04T18:20:00.000Z"},
      )
    )
    listed = await list_reconciliation_accounts(session, tenant.company_id, today="2026-10-04", with_status=False)
    by_key = {a["account_key"]: a for a in listed}
    # The skattekonto has no cash account; its balance is Skatteverket's saldo.
    subset(by_key["skattekonto"], {"balance": 265, "balance_at": "2026-10-04T18:20:00.000Z"})
    subset(by_key[bank_account_key(ID_A)], {"balance": Decimal("36053.97"), "balance_at": "2026-10-04T06:00:00+00:00"})
    subset(by_key[bank_account_key(ID_C)], {"balance": None, "balance_at": None})

  async def test_omits_the_skattekonto_when_the_company_has_neither_snapshot_nor_rows(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    await connection(session, tenant, "Okänd bank")
    await cash(session, tenant, ID_A, is_primary=True)
    listed = await list_reconciliation_accounts(session, tenant.company_id, today="2026-08-20", with_status=False)
    assert [a["kind"] for a in listed] == ["bank"]

  async def test_reads_a_quiet_but_freshly_synced_connection_as_current_not_stale(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    # A quiet bank and a healthy connection: staleness follows the
    # connection's last_synced_at, read in the same query as the bank names.
    await connection(session, tenant, "Lunar", "2026-08-20T04:00:00Z")  # synced this morning
    await cash(session, tenant, ID_A, is_primary=True)
    await newest_transaction(session, tenant, ID_A, "2026-08-01T06:00:00Z")  # newest transaction: 19 days old
    listed = await list_reconciliation_accounts(session, tenant.company_id, today="2026-08-20", with_status=False)
    subset(listed[0]["source"], {"type": "psd2", "synced_at": "2026-08-20T04:00:00+00:00", "stale": False})

  async def test_keeps_a_file_imported_account_on_its_transaction_timestamp(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # No connection to ask, so the newest transaction stays the only signal
    # and an account nothing has touched for weeks still reads stale.
    await cash(session, tenant, ID_A, connected=False)
    await newest_transaction(session, tenant, ID_A, "2026-08-01T06:00:00Z")
    real_rows = db.rows

    async def file_source(session: AsyncSession, sql: str, params: Any = None) -> list[dict[str, Any]]:
      found = await real_rows(session, sql, params)
      return [{**r, "source": "file"} for r in found] if "FROM cash_accounts" in sql else found

    monkeypatch.setattr(db, "rows", file_source)
    listed = await list_reconciliation_accounts(session, tenant.company_id, today="2026-08-20", with_status=False)
    subset(listed[0]["source"], {"type": "bank_file", "synced_at": "2026-08-01T06:00:00+00:00", "stale": True})

  async def test_computes_the_bank_status_through_the_existing_engine_with_the_account_scope_and_maps_it_to_the_common_shape(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    await connection(session, tenant, "Okänd bank")
    await cash(session, tenant, ID_A, is_primary=True, currency="SEK")
    await newest_transaction(session, tenant, ID_A, "2026-08-20T06:00:00Z")
    mocks.bank.result = bank_status(unmatched_transaction_count=2, unmatched_transaction_total=-1046, is_reconciled=False)

    listed = await list_reconciliation_accounts(session, tenant.company_id, today="2026-08-20", window_from="2026-01-01", window_to="2026-08-20")

    args, _ = mocks.bank.calls[0]
    assert args[1:] == (tenant.company_id, "2026-01-01", "2026-08-20", "1930", "SEK", ID_A, True)
    subset(listed[0]["status"], {"state": "open", "open_counts": {"proposed": 0, "unmatched_external": 2, "unmatched_ledger": 0}, "unexplained_difference": 0})


def manual_status(**overrides: Any) -> dict[str, Any]:
  return {
    "account_key": "manual:2350",
    "kind": "manual",
    "account_number": "2350",
    "currency": "SEK",
    "as_of": "2026-07-31T00:00:00.000Z",
    "stale": False,
    "external_balance": None,
    "ledger_balance": -250000,
    "difference": None,
    "unexplained_difference": None,
    "is_reconciled": False,
    "bridge": [],
    "counts": {"proposed": 0, "unmatched_external": 0, "unmatched_ledger": 0, "matched": 0, "ignored": 0},
    "skattekonto": None,
    "bank": None,
    "manual": {"specification": None},
    **overrides,
  }


class TestGetAccountStatus:
  async def test_dispatches_manual_keys_to_the_manual_adapter_with_the_window_end_as_the_balansdag(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    mocks.manual_status.result = manual_status()
    s = await get_account_status(session, tenant.company_id, "manual:2350", today="2026-08-20", window_to="2026-07-31")
    args, kwargs = mocks.manual_status.calls[0]
    assert (args[1:], kwargs) == ((tenant.company_id, "2350"), {"today": "2026-08-20", "as_of": "2026-07-31"})
    assert s is not None
    subset(s, {"account_key": "manual:2350", "external_balance": None, "signoff": None})

  async def test_shows_the_stated_balance_from_a_sign_off_made_for_the_same_balansdag_as_the_outside_side(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    mocks.manual_status.result = manual_status()
    await signoff(session, tenant, "manual:2350", "2026-07-31", -250000)
    s = await get_account_status(session, tenant.company_id, "manual:2350", today="2026-08-20", window_to="2026-07-31")
    assert s is not None
    subset(s, {"external_balance": -250000, "difference": 0, "unexplained_difference": 0, "is_reconciled": True})

  async def test_leaves_the_outside_side_unknown_when_the_sign_off_was_for_another_date(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    mocks.manual_status.result = manual_status()
    await signoff(session, tenant, "manual:2350", "2026-06-30", -260000)
    s = await get_account_status(session, tenant.company_id, "manual:2350", today="2026-08-20", window_to="2026-07-31")
    assert s is not None
    subset(s, {"external_balance": None, "unexplained_difference": None, "is_reconciled": False})

  async def test_returns_none_for_an_invalid_key_and_for_an_unknown_cash_account(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    assert await get_account_status(session, tenant.company_id, "nope") is None
    assert await get_account_status(session, tenant.company_id, bank_account_key(ID_A)) is None

  async def test_dispatches_skattekonto_to_its_engine_with_the_window(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    mocks.skv({"account_key": "skattekonto", "kind": "skattekonto"})
    s = await get_account_status(session, tenant.company_id, "skattekonto", today="2026-08-20", window_from="2026-07-01", window_to="2026-07-31")
    assert s == {"account_key": "skattekonto", "kind": "skattekonto", "signoff": None}
    args, kwargs = mocks.skattekonto.calls[0]
    assert (args[1:], kwargs) == ((tenant.company_id,), {"today": "2026-08-20", "window_from": "2026-07-01", "window_to": "2026-07-31"})

  async def test_builds_the_bank_bridge_in_the_1737_shape(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    await connection(session, tenant, "Okänd bank")
    await cash(session, tenant, ID_A, is_primary=True)
    await newest_transaction(session, tenant, ID_A, "2026-08-20T06:00:00Z")
    mocks.bank.result = bank_status(
      bank_transaction_total=122288,
      gl_1930_period_movement=122334,
      difference=-46,
      unmatched_transaction_total=-1046,
      unmatched_transaction_count=1,
      unmatched_gl_line_total=-1000,
      unmatched_gl_line_count=1,
      unexplained_difference=0,
      is_reconciled=False,
    )
    s = await get_account_status(session, tenant.company_id, bank_account_key(ID_A), today="2026-08-20")
    assert s is not None
    assert s["kind"] == "bank"
    assert [(b["key"], b["amount"]) for b in s["bridge"]] == [
      ("bank_transactions", 122288),
      ("unmatched_external", 1046),
      ("unmatched_ledger", -1000),
      ("ledger_balance", 122334),
    ]
    assert s["unexplained_difference"] == 0
    assert s["bank"]["bank_transaction_total"] == 122288

  async def test_exposes_the_bank_reported_balance_from_cash_accounts_on_the_bank_kind_f7(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    await connection(session, tenant, "Okänd bank")
    await cash(session, tenant, ID_A, balance=125430.5, available_balance=123930.5, balance_updated_at="2026-08-20T05:12:00Z")
    await newest_transaction(session, tenant, ID_A, "2026-08-20T06:00:00Z")
    mocks.bank.result = bank_status(difference=-46, unexplained_difference=0)
    s = await get_account_status(session, tenant.company_id, bank_account_key(ID_A), today="2026-08-20")
    assert s is not None
    # external_balance stays None for bank: sign-off persists it into
    # account_reconciliations and bokslutsbilagor computes closing - external
    # from that row, so a today-balance on a balansdag sign-off would print a
    # phantom differens. The reported balance lives only in the bank block.
    assert s["external_balance"] is None
    assert (s["difference"], s["unexplained_difference"]) == (-46, 0)
    subset(
      s["bank"],
      {"bank_reported_balance": 125430.5, "bank_reported_available_balance": 123930.5, "bank_balance_updated_at": "2026-08-20T05:12:00+00:00"},
    )

  @at_pin("bank.balance_check")
  async def test_adds_the_balance_check_for_the_account_beside_the_movement_bridge(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    await connection(session, tenant, "Okänd bank")
    reference = {"date": "2026-08-19", "type": "closingBooked", "fetched_at": "2026-08-20T05:12:00+00:00"}
    await cash(session, tenant, ID_A, is_primary=True, balance=1000, balance_updated_at="2026-08-20T05:12:00Z", balance_reference=reference)
    await newest_transaction(session, tenant, ID_A, "2026-08-20T06:00:00Z")
    check = {
      "as_of": "2026-08-19",
      "fetched_at": "2026-08-20T05:12:00Z",
      "balance_type": "closingBooked",
      "bank_balance": 1000,
      "booked_balance": 700,
      "difference": 300,
      "unbooked": {"count": 2, "total": 150},
      "before_history": {"history_start": "2026-06-01", "bank_balance": 400, "booked_balance": 300, "difference": 100},
      "ignored": {"count": 0, "total": 0},
      "rest": 50,
    }
    mocks.balance_check.result = {"check": check, "refusal": None}

    s = await get_account_status(session, tenant.company_id, bank_account_key(ID_A), today="2026-08-20")
    assert s is not None
    [(args, kwargs)] = mocks.balance_check.calls
    assert (args[1], kwargs) == (tenant.company_id, {})
    subset(args[2], {"id": ID_A, "ledger_account": "1930", "balance_reference": reference})
    subset(s["bank"], {"balance_check": check, "balance_check_refusal": None})
    # The movement verdict and everything sign-off reads stay as they were.
    assert (s["is_reconciled"], s["difference"], s["external_balance"]) == (True, 0, None)

  @at_pin("balanceCheckOn")
  async def test_reads_the_balance_check_on_the_day_a_sign_off_asks_for(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    await connection(session, tenant, "Okänd bank")
    await cash(session, tenant, ID_A, balance=1000, balance_updated_at="2026-08-20T05:12:00Z")
    await newest_transaction(session, tenant, ID_A, "2026-08-20T06:00:00Z")
    options: dict[str, Any] = {"today": "2026-08-20", "window_to": "2026-07-31", "balance_check_on": "2026-07-31"}
    await get_account_status(session, tenant.company_id, bank_account_key(ID_A), **options)
    [(args, kwargs)] = mocks.balance_check.calls
    assert (args[1], args[2]["id"], kwargs) == (tenant.company_id, ID_A, {"on": "2026-07-31"})

  @at_pin("bank.balance_check_refusal")
  async def test_says_why_there_is_no_balance_check(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    await connection(session, tenant, "Okänd bank")
    await cash(session, tenant, ID_A, currency="EUR")
    await newest_transaction(session, tenant, ID_A, "2026-08-20T06:00:00Z")
    mocks.bank.result = bank_status(currency="EUR")
    mocks.balance_check.result = {"check": None, "refusal": "FOREIGN_CURRENCY_ACCOUNT"}
    s = await get_account_status(session, tenant.company_id, bank_account_key(ID_A), today="2026-08-20")
    assert s is not None
    subset(s["bank"], {"balance_check": None, "balance_check_refusal": "FOREIGN_CURRENCY_ACCOUNT"})

  @at_pin("bank.balance_check")
  async def test_a_failed_balance_check_costs_only_that_block(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    await connection(session, tenant, "Okänd bank")
    await cash(session, tenant, ID_A, balance=1000, balance_updated_at="2026-08-20T05:12:00Z")
    await newest_transaction(session, tenant, ID_A, "2026-08-20T06:00:00Z")
    mocks.bank.result = bank_status(difference=-46)
    mocks.balance_check.result = RuntimeError("Kunde inte läsa räkenskapsår: timeout")
    s = await get_account_status(session, tenant.company_id, bank_account_key(ID_A), today="2026-08-20")
    assert s is not None
    assert s["difference"] == -46
    subset(s["bank"], {"balance_check": None, "balance_check_refusal": None, "bank_reported_balance": 1000})

  @at_pin("bank.no_bank_rows")
  async def test_never_calls_a_bank_account_without_a_single_bank_row_avstamd(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    # PH 195: a connected account the bank had delivered nothing for compared an empty bank side with an empty ledger
    # and read "Banken och bokföringen stämmer". Two zeros are no agreement.
    await connection(session, tenant, "Okänd bank", "2026-10-20T08:28:05Z")
    await cash(session, tenant, ID_A, balance=40.53, balance_updated_at="2026-10-20T07:48:46Z")
    mocks.bank.result = bank_status(
      bank_transaction_total=0,
      bank_transaction_count=0,
      gl_1930_balance=0,
      gl_1930_period_movement=0,
      matched_count=0,
      history_start=None,
      is_reconciled=True,
    )
    s = await get_account_status(session, tenant.company_id, bank_account_key(ID_A), today="2026-10-20")
    assert s is not None
    assert (s["difference"], s["is_reconciled"]) == (0, False)
    assert s["bank"]["no_bank_rows"] is True

  @at_pin("bank.no_bank_rows")
  async def test_keeps_a_quiet_window_on_an_account_with_bank_history_avstamd(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    await connection(session, tenant, "Okänd bank")
    await cash(session, tenant, ID_A)
    await newest_transaction(session, tenant, ID_A, "2026-10-01T06:00:00Z")
    mocks.bank.result = bank_status(
      bank_transaction_total=0, bank_transaction_count=0, gl_1930_period_movement=0, history_start="2025-01-20", is_reconciled=True
    )
    s = await get_account_status(session, tenant.company_id, bank_account_key(ID_A), today="2026-10-20")
    assert s is not None
    assert s["is_reconciled"] is True
    assert s["bank"]["no_bank_rows"] is False

  async def test_leaves_external_balance_none_on_the_bank_kind_when_no_balance_was_ever_synced(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    await connection(session, tenant, "Okänd bank")
    await cash(session, tenant, ID_A)
    await newest_transaction(session, tenant, ID_A, "2026-08-20T06:00:00Z")
    s = await get_account_status(session, tenant.company_id, bank_account_key(ID_A), today="2026-08-20")
    assert s is not None
    assert s["external_balance"] is None
    subset(s["bank"], {"bank_reported_balance": None, "bank_reported_available_balance": None, "bank_balance_updated_at": None})

  async def test_suppresses_a_stored_balance_that_has_no_timestamp_age_unknown_unusable(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    await connection(session, tenant, "Okänd bank")
    await cash(session, tenant, ID_A, balance=500, available_balance=400)
    await newest_transaction(session, tenant, ID_A, "2026-08-20T06:00:00Z")
    s = await get_account_status(session, tenant.company_id, bank_account_key(ID_A), today="2026-08-20")
    assert s is not None
    subset(s["bank"], {"bank_reported_balance": None, "bank_reported_available_balance": None, "bank_balance_updated_at": None})


class TestBankRowNameAndConnectionScope:
  """Additions (no TS counterpart): `a.name ?? 'Bankkonto <account>'` falls back only on NULL, and the connection read
  is scoped to the company (Accounted had RLS on bank_connections)."""

  async def test_an_empty_name_stays_empty_and_a_null_name_falls_back(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    await cash(session, tenant, ID_A, is_primary=True, connected=False)
    await cash(session, tenant, ID_C, ledger_account="1931", connected=False)
    await session.execute(text("UPDATE cash_accounts SET name = '' WHERE id = :id"), {"id": UUID(ID_A)})
    await session.execute(text("UPDATE cash_accounts SET name = NULL WHERE id = :id"), {"id": UUID(ID_C)})
    listed = await list_reconciliation_accounts(session, tenant.company_id, today="2026-08-20", with_status=False)
    names = {a["account_key"]: a["name"] for a in listed}
    assert names[bank_account_key(ID_A)] == ""
    assert names[bank_account_key(ID_C)] == "Bankkonto 1931"

  async def test_another_companys_connection_is_not_read(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    other = await seed_company(session)
    await connection(session, other, "Swedbank", "2026-08-19T06:00:00Z")
    await cash(session, tenant, ID_A, is_primary=True)
    listed = await list_reconciliation_accounts(session, tenant.company_id, today="2026-08-20", with_status=False)
    [row] = [a for a in listed if a["account_key"] == bank_account_key(ID_A)]
    assert row["logo_url"] != "/logos/banks/swedbank.png"
    assert row["source"]["synced_at"] is None
