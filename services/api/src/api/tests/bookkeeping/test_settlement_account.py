"""lib/bookkeeping/__tests__/settlement-account.test.ts: the settlement account of a transaction and of a payment with
no bank row of its own, against real cash_accounts rows.

The TS mocked Supabase. Here the reads run against Postgres; the branches real rows cannot reach (a read error, a row
without ledger_account, which the NOT NULL / length >= 4 constraints forbid) replace the module's read helper, as the
TS queued a `{data, error}` result. The TS's filter assertions (findCalls) are covered by rows the filter must skip.

banking's primaryIneligibleReason is faked with its TS body while it is a PortStub.
"""

import re
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import settlement_account
from api.bookkeeping.service import BookkeepingDatabaseError
from api.bookkeeping.settlement_account import resolve_primary_bank_account, resolve_settlement_account
from api.cash_accounts import service as cash_accounts
from api.common.errors import error_response, get_structured_error
from api.common.structured_errors import get_error_entry
from api.tests.fixtures.pg import seed_company
from api.tests.tenancy.conftest import fake_while_stubbed
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_BANK_ACCOUNT = re.compile(r"19[2-9][0-9]")


def primary_ineligible_reason(account: Any) -> str | None:
  """cash-accounts/primary.ts primaryIneligibleReason (with invoice-payee.ts isBankCashAccount)."""
  if not account.get("enabled"):
    return "disabled"
  if (account.get("currency") or "").upper() != "SEK":
    return "not_sek"
  if _BANK_ACCOUNT.fullmatch(account["ledger_account"]) is None:
    return "not_bank_account"
  return None


@pytest.fixture(autouse=True)
def _banking_stub(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_while_stubbed(monkeypatch, cash_accounts, "primary_ineligible_reason", primary_ineligible_reason, {"enabled": True})


class Log:
  """The TS's `{ warn: vi.fn() }` logger."""

  def __init__(self) -> None:
    self.warnings: list[tuple[str, dict[str, Any]]] = []

  def warning(self, message: str, **fields: Any) -> None:
    self.warnings.append((message, fields))


async def company(session: AsyncSession) -> UUID:
  return (await seed_company(session)).company_id


async def cash_row(session: AsyncSession, company_id: UUID, ledger: str, *, currency: str = "SEK", enabled: bool = True, is_primary: bool = False) -> str:
  row_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO cash_accounts (id, company_id, ledger_account, currency, is_primary, enabled, source)
      VALUES (:id, :c, :l, :cur, :p, :en, 'manual')
    """),
    {"id": row_id, "c": company_id, "l": ledger, "cur": currency, "p": is_primary, "en": enabled},
  )
  return str(row_id)


def failing_read(monkeypatch: pytest.MonkeyPatch, message: str = "boom") -> None:
  async def fail(*_: Any) -> list[dict[str, Any]]:
    raise DBAPIError("SELECT", {}, Exception(message))

  monkeypatch.setattr(settlement_account, "_fetch_all", fail)


def read_returns(monkeypatch: pytest.MonkeyPatch, *results: list[dict[str, Any]]) -> None:
  queue = list(results)

  async def read(*_: Any) -> list[dict[str, Any]]:
    return queue.pop(0)

  monkeypatch.setattr(settlement_account, "_fetch_all", read)


# ── resolveSettlementAccount: no cash_account_id, the single-enabled-account currency fallback (#1722) ──────────


async def test_resolves_the_single_enabled_account_for_the_currency_instead_of_1930(session: AsyncSession) -> None:
  c = await company(session)
  await cash_row(session, c, "1920")
  # Narrowed to enabled accounts in the transaction's currency (SEK by default), in this company only.
  await cash_row(session, c, "1940", enabled=False)
  await cash_row(session, c, "1939", currency="EUR")
  await cash_row(session, await company(session), "1950")
  assert await resolve_settlement_account(session, c, None, Log()) == "1920"


async def test_filters_candidates_by_the_currency_argument(session: AsyncSession) -> None:
  c = await company(session)
  await cash_row(session, c, "1920")
  await cash_row(session, c, "1939", currency="EUR")
  assert await resolve_settlement_account(session, c, None, Log(), "EUR") == "1939"


async def test_keeps_the_1930_fallback_when_the_company_has_no_enabled_account_in_the_currency(session: AsyncSession) -> None:
  c = await company(session)
  await cash_row(session, c, "1939", currency="EUR")
  assert await resolve_settlement_account(session, c, None, Log(), "SEK") == "1930"


async def test_keeps_the_1930_fallback_when_several_enabled_accounts_share_the_currency(session: AsyncSession) -> None:
  c = await company(session)
  await cash_row(session, c, "1920")
  await cash_row(session, c, "1940")
  assert await resolve_settlement_account(session, c, None, Log()) == "1930"


async def test_warns_and_keeps_the_1930_fallback_when_the_candidate_lookup_errors(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  failing_read(monkeypatch)
  log = Log()
  assert await resolve_settlement_account(session, "company-1", None, log) == "1930"
  message, fields = log.warnings[0]
  assert message == "settlement-account currency fallback lookup failed; defaulting to 1930"
  assert fields["companyId"] == "company-1"
  assert fields["currency"] == "SEK"


async def test_warns_and_keeps_the_1930_fallback_when_the_single_row_has_no_ledger_account(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  read_returns(monkeypatch, [{"ledger_account": None}])
  log = Log()
  assert await resolve_settlement_account(session, "company-1", None, log) == "1930"
  assert log.warnings == [
    ("settlement-account currency fallback row has no ledger_account; defaulting to 1930", {"companyId": "company-1", "currency": "SEK"})
  ]


async def test_returns_the_linked_cash_account_ledger_account(session: AsyncSession) -> None:
  c = await company(session)
  ca = await cash_row(session, c, "1940")
  assert await resolve_settlement_account(session, c, ca, Log()) == "1940"


# ── explicit cash_account_id and the transaction's currency (feedback seq 753539) ───────────────────────────────


@pytest.mark.parametrize(("account_currency", "tx_currency"), [("XXX", "SEK"), ("SEK", "USD"), ("EUR", "SEK")])
async def test_refuses_a_linked_account_in_another_currency(session: AsyncSession, account_currency: str, tx_currency: str) -> None:
  c = await company(session)
  ca = await cash_row(session, c, "1930", currency=account_currency)
  with pytest.raises(Exception) as raised:
    await resolve_settlement_account(session, c, ca, Log(), tx_currency)
  err = raised.value
  assert getattr(err, "code", None) == "BANK_BOOKING_CURRENCY_MISMATCH"
  assert f"in {tx_currency} but its bank account 1930 is in {account_currency}" in str(err)
  # What an agent and the dashboard receive: the registered code, its Swedish sentence, not retryable, 409.
  structured = get_structured_error(err)
  entry = get_error_entry("BANK_BOOKING_CURRENCY_MISMATCH")
  assert entry is not None
  assert structured.code == "BANK_BOOKING_CURRENCY_MISMATCH"
  assert structured.message_sv == entry.message_sv
  assert structured.retryable is False
  assert error_response(err).status_code == 409


async def test_returns_a_linked_account_in_the_transaction_currency(session: AsyncSession) -> None:
  c = await company(session)
  ca = await cash_row(session, c, "1932", currency="EUR")
  assert await resolve_settlement_account(session, c, ca, Log(), "EUR") == "1932"


async def test_does_not_check_a_caller_that_omits_the_currency(session: AsyncSession) -> None:
  c = await company(session)
  ca = await cash_row(session, c, "1930", currency="XXX")
  assert await resolve_settlement_account(session, c, ca, Log()) == "1930"


async def test_throws_a_bookkeeping_database_error_instead_of_falling_back_when_the_lookup_errors(
  session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
  failing_read(monkeypatch)
  with pytest.raises(BookkeepingDatabaseError) as raised:
    await resolve_settlement_account(session, "company-1", str(uuid4()), Log())
  assert raised.value.operation == "resolve_settlement_account"
  assert "boom" in str(raised.value)


async def test_a_cash_account_id_that_is_not_a_uuid_is_a_database_error(session: AsyncSession) -> None:
  """Not a TS case: PostgREST refuses `eq('id', 'ca-unknown')` on a uuid column (22P02); so does the cast here."""
  c = await company(session)
  with pytest.raises(BookkeepingDatabaseError):
    await resolve_settlement_account(session, c, "ca-unknown", Log())


async def test_falls_back_to_1930_when_cash_account_id_does_not_match_any_row(session: AsyncSession) -> None:
  c = await company(session)
  other = await cash_row(session, await company(session), "1940")
  # Another company's account matches no row of this company's.
  assert await resolve_settlement_account(session, c, other, Log()) == "1930"
  assert await resolve_settlement_account(session, c, str(uuid4()), Log()) == "1930"


async def test_falls_back_to_1930_and_warns_when_the_row_has_no_ledger_account(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  read_returns(monkeypatch, [{"ledger_account": None}])
  log = Log()
  assert await resolve_settlement_account(session, "company-1", "ca-1", log) == "1930"
  assert log.warnings == [("settlement-account lookup returned no ledger_account; defaulting to 1930", {"cashAccountId": "ca-1"})]


# ── resolvePrimaryBankAccount (#3097) ──────────────────────────────────────────────────────────────────────────


async def test_returns_the_primary_ledger_account_when_it_is_an_enabled_sek_bank_account(session: AsyncSession) -> None:
  c = await company(session)
  await cash_row(session, c, "1931", is_primary=True)
  await cash_row(session, c, "1940")  # another enabled SEK account: no fallback listing is consulted
  await cash_row(session, await company(session), "1920", is_primary=True)  # scoped to the company
  assert await resolve_primary_bank_account(session, c, Log()) == "1931"


async def test_keeps_1930_for_a_company_whose_primary_is_1930(session: AsyncSession) -> None:
  c = await company(session)
  await cash_row(session, c, "1930", is_primary=True)
  assert await resolve_primary_bank_account(session, c, Log()) == "1930"


async def test_never_lands_on_a_disabled_primary_but_the_only_enabled_sek_account(session: AsyncSession) -> None:
  c = await company(session)
  await cash_row(session, c, "1930", enabled=False, is_primary=True)
  await cash_row(session, c, "1931")
  await cash_row(session, c, "1932", currency="EUR")
  log = Log()
  assert await resolve_primary_bank_account(session, c, log) == "1931"
  assert log.warnings == [
    ("primary cash account cannot carry a payment; resolving without it", {"companyId": str(c), "ledgerAccount": "1930", "reason": "disabled"})
  ]


async def test_skips_a_foreign_currency_primary(session: AsyncSession) -> None:
  c = await company(session)
  await cash_row(session, c, "1932", currency="EUR", is_primary=True)
  await cash_row(session, c, "1931")
  assert await resolve_primary_bank_account(session, c, Log()) == "1931"


async def test_skips_a_non_bank_primary(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  """The TS case's second iteration as it queued it: a 1910 primary, then one enabled SEK candidate. (In the database
  an enabled SEK 1910 primary is itself a second candidate of the fallback listing, so the reads are queued.)"""
  read_returns(monkeypatch, [{"ledger_account": "1910", "enabled": True, "currency": "SEK"}], [{"ledger_account": "1931"}])
  assert await resolve_primary_bank_account(session, "company-1", Log()) == "1931"


async def test_keeps_the_legacy_1930_when_the_company_has_no_cash_accounts_at_all(session: AsyncSession) -> None:
  c = await company(session)
  assert await resolve_primary_bank_account(session, c, Log()) == "1930"


async def test_keeps_1930_with_no_usable_primary_and_several_enabled_sek_accounts(session: AsyncSession) -> None:
  c = await company(session)
  await cash_row(session, c, "1931")
  await cash_row(session, c, "1932")
  assert await resolve_primary_bank_account(session, c, Log()) == "1930"


async def test_throws_on_a_failed_primary_lookup_instead_of_booking_on_1930(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  failing_read(monkeypatch)
  with pytest.raises(BookkeepingDatabaseError) as raised:
    await resolve_primary_bank_account(session, "company-1", Log())
  assert raised.value.name == "BookkeepingDatabaseError"
  assert raised.value.operation == "resolve_settlement_account"
  assert "boom" in str(raised.value)
