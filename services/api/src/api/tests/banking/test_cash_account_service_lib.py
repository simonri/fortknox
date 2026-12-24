"""Port of src/lib/cash-accounts/__tests__/service.test.ts (69 cases): defaultLedgerForCurrency,
getRevokedConnectionIds, findFreeLedgerAccount, allocatePsd2LedgerAccount, resolvePsd2LedgerAccount, pickKeeper,
sameCashAccount, normalizeIban, upsertFromPsd2 and ensureManualCashAccount (api.cash_accounts.service and .psd2; the
last two ported by banking.api.06, the rest early by banking.api.01).

The TS mocked the Supabase client with the company's rows; here they are real rows (cash_world.World). A lookup that
errors is its table being unreadable (cash_world.hidden). syncMappedAccounts (import_export) is observed with a
recorder, as the TS's vi.mock did. The promotion RPC behind upsertFromPsd2 is replaced by a recorder for its boundary
cases (its own invariants live in the cash-account-promotion pg suite). ensureManualCashAccount's queued write
results are real statements: a BEFORE UPDATE trigger that skips the row (the guarded UPDATE matches nothing), one
that raises (the write fails), and a winner row landed just before the INSERT (the 23505 race). "the onboarding
preview hands out what the server would" compares against import_export's onboarding-books ledger preview, a stub
until that module lands (needs_stub); the server half of each case runs in the same test."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.cash_accounts import psd2
from api.cash_accounts import service as cash_service
from api.cash_accounts.ledger_slots import default_ledger_for_currency, normalize_iban
from api.cash_accounts.manage import CashAccountRpcError
from api.cash_accounts.service import (
  CashAccountServiceError,
  ensure_manual_cash_account,
  find_cash_account_currency_mismatch,
  find_free_ledger_account,
  get_revoked_connection_ids,
  is_cash_account_currency_mismatch,
  is_cash_account_disabled_payee,
  same_cash_account,
  upsert_from_psd2,
)
from api.cash_accounts.twins import pick_keeper
from api.models.user import User
from api.sie import service as sie_service
from api.tests.banking.cash_world import World, hidden, statements
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import refuse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

OWN = "SE4550000000058398257466"
OTHER = "SE9912000000000000000001"


@pytest_asyncio.fixture
async def w(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user.id)


class Sync:
  """mockSyncMappedAccounts: every call recorded, answering `result`."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.calls: list[tuple[Any, ...]] = []
    self.result: dict[str, Any] = {"created": 1, "renamed": 0, "renamedAccounts": [], "renameFailed": 0, "error": None}

    async def sync(session: Any, company_id: Any, user_id: Any, mappings: list[dict[str, Any]], update_account_names: bool) -> dict[str, Any]:
      self.calls.append((company_id, user_id, mappings, update_account_names))
      return self.result

    monkeypatch.setattr(sie_service, "sync_mapped_accounts", sync)


@pytest.fixture
def sync(monkeypatch: pytest.MonkeyPatch) -> Sync:
  return Sync(monkeypatch)


def held(n: int, connection: str = "conn-1") -> dict[str, Any]:
  return {"ledger_account": str(n), "bank_connection_id": connection, "iban": None}


async def free(w: World, currency: str, exclude: set[str] | None = None, *, iban: str | None = None) -> str | None:
  return await find_free_ledger_account(w.session, w.company_id, currency, exclude or set(), iban=iban)


class TestDefaultLedgerForCurrency:
  def test_maps_the_four_known_currencies_and_falls_back_to_1930(self) -> None:
    assert default_ledger_for_currency("SEK") == "1930"
    assert default_ledger_for_currency("eur") == "1932"
    assert default_ledger_for_currency("USD") == "1933"
    assert default_ledger_for_currency("GBP") == "1934"
    assert default_ledger_for_currency("NOK") == "1930"


@pytest.mark.asyncio
class TestGetRevokedConnectionIds:
  async def test_returns_only_the_ids_whose_connection_is_revoked(self, w: World) -> None:
    await w.connections({"conn-a": "revoked", "conn-b": "active"})
    revoked = await get_revoked_connection_ids(w.session, w.company_id, [w.id("conn-a"), w.id("conn-b")])
    assert revoked == {w.id("conn-a")}

  async def test_returns_an_empty_set_without_querying_when_no_ids_are_given(self, w: World) -> None:
    async with statements(w.session) as seen:
      revoked = await get_revoked_connection_ids(w.session, w.company_id, [])
    assert revoked == set()
    assert seen == []

  async def test_treats_every_connection_as_active_when_the_lookup_fails(self, w: World) -> None:
    await w.connections({"conn-a": "revoked"})
    async with hidden(w.session, "bank_connections"):
      assert await get_revoked_connection_ids(w.session, w.company_id, [w.id("conn-a")]) == set()


@pytest.mark.asyncio
class TestFindFreeLedgerAccount:
  async def test_returns_the_currency_default_when_nothing_holds_it(self, w: World) -> None:
    assert await free(w, "SEK") == "1930"
    assert await free(w, "EUR") == "1932"

  async def test_returns_the_default_when_only_a_manual_row_holds_it(self, w: World) -> None:
    # The seeded 1930 row has no bank connection: upsertFromPsd2 promotes it in place, so the slot counts as free.
    await w.rows({"ledger_account": "1930", "bank_connection_id": None, "currency": "SEK"})
    assert await free(w, "SEK") == "1930"

  async def test_returns_the_default_when_it_is_held_only_by_a_revoked_connection(self, w: World) -> None:
    # Disconnecting a bank releases its ledger claims. Rows orphaned before that fix still point at the revoked
    # connection; they must count as manual holders so a reconnect lands back on 1930, not 1939 (issue #916).
    await w.connections({"conn-revoked": "revoked"})
    await w.rows({"ledger_account": "1930", "bank_connection_id": "conn-revoked", "currency": "SEK"})
    assert await free(w, "SEK") == "1930"

  async def test_overflows_to_1931_when_a_connected_row_holds_the_default(self, w: World) -> None:
    await w.connections({"conn-1": "active"})
    await w.rows(held(1930))
    assert await free(w, "SEK") == "1931"

  async def test_still_overflows_when_the_revoked_status_lookup_fails(self, w: World) -> None:
    await w.connections({"conn-revoked": "revoked"})
    await w.rows(held(1930, "conn-revoked"))
    async with hidden(w.session, "bank_connections"):
      assert await free(w, "SEK") == "1931"

  async def test_keeps_revoked_held_rows_blocking_overflow_slots(self, w: World) -> None:
    # The revoked-held row on 1931 keeps its history on that slot; handing the slot to a different account would steal
    # it via promote-in-place.
    await w.connections({"conn-active": "active", "conn-revoked": "revoked"})
    await w.rows(held(1930, "conn-active"), held(1931, "conn-revoked"))
    assert await free(w, "SEK") == "1935"

  async def test_never_hands_out_another_currency_default_as_an_overflow_slot(self, w: World) -> None:
    await w.rows(held(1930), held(1931))
    # 1932/1933/1934 are reserved for EUR/USD/GBP: next free is 1935.
    assert await free(w, "SEK") == "1935"

  async def test_does_not_steal_a_manual_account_on_an_overflow_slot(self, w: World) -> None:
    # Manual (e.g. SIE-imported) account on 1931: promoting it would silently repoint an unrelated account.
    await w.rows(held(1930), {"ledger_account": "1931", "bank_connection_id": None})
    assert await free(w, "SEK") == "1935"

  async def test_honors_the_exclude_set_for_slots_assigned_earlier_in_the_caller_loop(self, w: World) -> None:
    assert await free(w, "SEK", {"1930", "1931"}) == "1935"

  async def test_returns_null_when_every_slot_in_1931_1959_is_taken(self, w: World) -> None:
    await w.rows(held(1930), *(held(n) for n in range(1931, 1960)))
    assert await free(w, "SEK") is None

  async def test_returns_null_when_the_lookup_fails(self, w: World) -> None:
    async with hidden(w.session, "cash_accounts"):
      assert await free(w, "SEK") is None


@pytest.mark.asyncio
class TestFindFreeLedgerAccountSameBankAccountHolder:
  # promote_psd2_cash_account refuses to take over a holder in another currency or with another IBAN
  # (CASH_ACCOUNT_KEEPER_IDENTITY_CONFLICT) and rolls back the whole bank callback, so the allocator applies the same
  # rule (crm#129).

  async def test_overflows_past_a_manual_1930_that_carries_another_iban(self, w: World) -> None:
    await w.rows({"ledger_account": "1930", "bank_connection_id": None, "iban": OTHER, "currency": "SEK"})
    assert await free(w, "SEK", iban=OWN) == "1931"

  async def test_takes_over_a_manual_1930_that_carries_the_same_iban_however_it_is_formatted(self, w: World) -> None:
    await w.rows({"ledger_account": "1930", "bank_connection_id": None, "iban": "se45 5000 0000 0583 9825 7466", "currency": "SEK"})
    assert await free(w, "SEK", iban=OWN) == "1930"

  async def test_takes_over_a_manual_1930_without_an_iban(self, w: World) -> None:
    await w.rows({"ledger_account": "1930", "bank_connection_id": None, "iban": None, "currency": "SEK"})
    assert await free(w, "SEK", iban=OWN) == "1930"

  async def test_overflows_past_a_revoked_connection_row_that_carries_another_iban(self, w: World) -> None:
    await w.connections({"conn-revoked": "revoked"})
    await w.rows({"ledger_account": "1930", "bank_connection_id": "conn-revoked", "iban": OTHER, "currency": "SEK"})
    assert await free(w, "SEK", iban=OWN) == "1931"

  async def test_overflows_past_a_manual_holder_in_another_currency(self, w: World) -> None:
    # A NOK account has no default of its own and asks for 1930 like SEK.
    await w.rows({"ledger_account": "1930", "bank_connection_id": None, "iban": None, "currency": "SEK"})
    assert await free(w, "NOK", iban=OWN) == "1931"

  async def test_an_account_without_an_iban_never_takes_over_a_holder_that_has_one(self, w: World) -> None:
    await w.rows({"ledger_account": "1930", "bank_connection_id": None, "iban": OTHER, "currency": "SEK"})
    assert await free(w, "SEK", iban=None) == "1931"
    assert await free(w, "SEK") == "1931"

  async def test_lands_a_new_sek_account_on_the_first_free_overflow_slot_in_a_crowded_19xx_range(self, w: World) -> None:
    # 1930 manual with another IBAN, 1931 EUR and 1932 USD on live connections, 1935 and 1936 manual, 1940 live.
    await w.connections({"conn-live": "active"})
    await w.rows(
      {"ledger_account": "1930", "bank_connection_id": None, "iban": OTHER, "currency": "SEK"},
      {"ledger_account": "1931", "bank_connection_id": "conn-live", "iban": "SE1", "currency": "EUR"},
      {"ledger_account": "1932", "bank_connection_id": "conn-live", "iban": "SE2", "currency": "USD"},
      {"ledger_account": "1935", "bank_connection_id": None, "currency": "SEK"},
      {"ledger_account": "1936", "bank_connection_id": None, "currency": "SEK"},
      {"ledger_account": "1940", "bank_connection_id": "conn-live", "iban": "SE3", "currency": "SEK"},
    )
    assert await free(w, "SEK", iban=OWN) == "1937"


# Fictitious numbers. The bank lists an empty second account first; the onboarding details on the seeded 1930 row name the
# company's own account.
SECOND: dict[str, Any] = {"iban": "SE0150000000055011112222", "bban": "55011112222", "currency": "SEK"}
NAMED: dict[str, Any] = {"iban": "SE0250000000055013334444", "bban": "55013334444", "currency": "SEK"}


async def place(w: World, account: dict[str, Any], consent: list[dict[str, Any]], exclude: set[str] | None = None) -> str | None:
  return await find_free_ledger_account(w.session, w.company_id, "SEK", exclude or set(), iban=account["iban"], bban=account["bban"], consent=consent)


async def resolve_each(w: World, consent: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """The picker's loop: each account of the consent in the bank's order, the ledgers handed out so far excluded."""
  used: set[str] = set()
  resolved: list[dict[str, Any]] = []
  for account in consent:
    answer = await resolve(w, {**account, "consent": consent, "exclude": set(used), "prepareOnly": True})
    assert answer is not None
    resolved.append(answer)
    used.add(answer["ledgerAccount"])
  return resolved


@pytest.mark.asyncio
class TestFindFreeLedgerAccountSeededRowGoesToTheAccountItsPaymentDetailsName:
  CONSENT = (SECOND, NAMED)

  async def seeded(self, w: World, account_number: str) -> None:
    await w.rows({"ledger_account": "1930", "bank_connection_id": None, "iban": None, "clearing_number": "5501", "account_number": account_number})

  async def test_lets_the_named_account_take_1930_whichever_order_the_bank_lists_them_in(self, w: World) -> None:
    await self.seeded(w, "3334444")
    assert await place(w, SECOND, [*self.CONSENT]) == "1931"
    assert await place(w, NAMED, [*self.CONSENT], {"1931"}) == "1930"

  async def test_keeps_the_first_come_rule_when_the_details_name_no_account_of_the_consent(self, w: World) -> None:
    await self.seeded(w, "9999999")
    assert await place(w, SECOND, [*self.CONSENT]) == "1930"

  async def test_keeps_the_first_come_rule_for_a_caller_that_passes_no_consent(self, w: World) -> None:
    await self.seeded(w, "3334444")
    assert await free(w, "SEK", iban=SECOND["iban"]) == "1930"

  async def test_resolve_hands_the_same_answer_to_each_account_of_the_consent(self, w: World) -> None:
    await self.seeded(w, "3334444")
    assert [r["ledgerAccount"] for r in await resolve_each(w, [*self.CONSENT])] == ["1931", "1930"]


@pytest.mark.asyncio
class TestFindFreeLedgerAccountSeededRowWhoseDetailsAreOnlyAPrintedIban:
  # The seeded 1930 row has no clearing or account number, only the IBAN its invoices print (payee_iban), and that IBAN
  # is the company's own account. The bank lists another account first.
  FIRST = {"iban": "SE3180000842200000001861", "bban": "842200000001861", "currency": "SEK"}
  PRINTED = {"iban": "SE7080000842200000006309", "bban": "842200000006309", "currency": "SEK"}
  SEEDED = {"id": "seeded-row", "ledger_account": "1930", "bank_connection_id": None, "iban": None, "payee_iban": "SE70 8000 0842 2000 0000 6309"}

  async def test_lets_the_account_the_printed_iban_names_take_1930_not_the_one_the_bank_lists_first(self, w: World) -> None:
    await w.rows(self.SEEDED)
    assert await place(w, self.FIRST, [self.FIRST, self.PRINTED]) == "1931"
    assert await place(w, self.PRINTED, [self.FIRST, self.PRINTED], {"1931"}) == "1930"

  async def test_resolve_suggests_1930_for_the_named_account_in_the_picker(self, w: World) -> None:
    await w.rows(self.SEEDED)
    assert [r["ledgerAccount"] for r in await resolve_each(w, [self.FIRST, self.PRINTED])] == ["1931", "1930"]

  async def test_never_moves_the_seeded_row_to_another_account_when_the_named_account_has_a_row_of_its_own(self, w: World) -> None:
    await w.rows(self.SEEDED, {"id": "own-row", "ledger_account": "1931", "bank_connection_id": None, "iban": self.PRINTED["iban"]})
    assert await place(w, self.FIRST, [self.FIRST, self.PRINTED]) != "1930"
    first, printed = await resolve_each(w, [self.FIRST, self.PRINTED])
    assert "1930" not in (first["ledgerAccount"], printed["ledgerAccount"])
    assert first["reuseCashAccountId"] != "seeded-row"
    assert (printed["ledgerAccount"], printed["reuseCashAccountId"]) == ("1931", "own-row")


async def allocate(w: World, input_: dict[str, Any]) -> str | None:
  return await psd2.allocate_psd2_ledger_account(w.session, w.company_id, w.user_id, input_)


async def resolve(w: World, input_: dict[str, Any]) -> dict[str, Any] | None:
  resolved = await psd2.resolve_psd2_ledger_account(w.session, w.company_id, w.user_id, input_)
  return None if resolved is None else {**resolved, "reuseCashAccountId": w.label(resolved["reuseCashAccountId"])}


@pytest.mark.asyncio
class TestAllocatePsd2LedgerAccount:
  async def test_prepares_an_available_ledger_without_creating_a_chart_row(self, w: World, sync: Sync) -> None:
    assert await allocate(w, {"currency": "SEK", "prepareOnly": True}) == "1930"
    assert sync.calls == []

  @pytest.mark.parametrize("table", ["cash_accounts", "chart_of_accounts"])
  async def test_aborts_preparation_on_a_failed_lookup_without_chart_writes(self, w: World, sync: Sync, table: str) -> None:
    """it.each(['error', 'chartError']): the cash_accounts read, then the chart read, unavailable."""
    async with hidden(w.session, table):
      with pytest.raises(DBAPIError, match="does not exist"):
        await allocate(w, {"currency": "SEK", "prepareOnly": True})
    assert sync.calls == []

  async def test_does_not_allocate_after_a_failed_physical_account_lookup_during_preparation(self, w: World, sync: Sync) -> None:
    async with hidden(w.session, "cash_accounts"):
      with pytest.raises(DBAPIError, match="does not exist"):
        await resolve(w, {"iban": "SE1234", "currency": "SEK", "prepareOnly": True})
    assert sync.calls == []

  async def test_does_not_choose_an_overflow_ledger_when_connection_status_is_unavailable_during_preparation(self, w: World, sync: Sync) -> None:
    await w.connections({"conn-revoked": "revoked"})
    await w.rows(held(1930, "conn-revoked"))
    async with hidden(w.session, "bank_connections"):
      with pytest.raises(DBAPIError) as raised:
        await resolve(w, {"currency": "SEK", "prepareOnly": True})
    # The status read's own error propagates as it came (the TS: rejects with its message and code).
    assert getattr(raised.value.orig, "sqlstate", None) == "42P01"
    assert sync.calls == []

  async def test_allocates_a_slot_and_ensures_it_exists_in_the_chart_of_accounts(self, w: World, sync: Sync) -> None:
    await w.rows(held(1930))
    assert await allocate(w, {"currency": "SEK", "accountName": "Sparkonto"}) == "1931"
    assert len(sync.calls) == 1
    company_id, user_id, mappings, _ = sync.calls[0]
    assert company_id == w.company_id
    assert user_id == w.user_id
    # The chart account gets a BAS-style name, never the bank-reported account name: ASPSPs report the account HOLDER
    # (the company) as the name (issue #1643 problem 3).
    assert len(mappings) == 1
    assert {k: mappings[0][k] for k in ("sourceAccount", "targetAccount", "sourceName")} == {
      "sourceAccount": "1931",
      "targetAccount": "1931",
      "sourceName": "Bankkonto SEK",
    }

  async def test_uses_the_bas_reference_name_when_the_allocated_slot_is_a_standard_account(self, w: World, sync: Sync) -> None:
    await w.rows(held(1930))
    # Every free-use slot below 1940 is already assigned earlier in the caller's loop, so the allocator lands on 1940
    # Övriga bankkonton.
    exclude = {"1931", "1935", "1936", "1937", "1938", "1939"}
    assert await allocate(w, {"currency": "SEK", "accountName": "Arcim AB", "exclude": exclude}) == "1940"
    mapping = sync.calls[0][2][0]
    assert {k: mapping[k] for k in ("sourceAccount", "targetAccount", "sourceName", "targetName")} == {
      "sourceAccount": "1940",
      "targetAccount": "1940",
      "sourceName": "Övriga bankkonton",
      "targetName": "Övriga bankkonton",
    }

  async def test_names_the_chart_account_after_the_currency_regardless_of_account_name(self, w: World, sync: Sync) -> None:
    await allocate(w, {"currency": "EUR"})
    assert sync.calls[0][2][0]["sourceName"] == "Bankkonto EUR"

  async def test_returns_null_when_the_chart_sync_fails(self, w: World, sync: Sync) -> None:
    sync.result = {"created": 0, "renamed": 0, "renamedAccounts": [], "renameFailed": 0, "error": "chart unavailable"}
    assert await allocate(w, {"currency": "SEK"}) is None

  async def test_returns_null_when_no_slot_is_free(self, w: World, sync: Sync) -> None:
    await w.rows(held(1930), *(held(n) for n in range(1931, 1960)))
    assert await allocate(w, {"currency": "SEK"}) is None
    assert sync.calls == []


@pytest.mark.asyncio
class TestFindFreeLedgerAccountChartAwareness:
  async def test_skips_an_overflow_slot_that_already_names_a_bank_account_in_the_chart(self, w: World) -> None:
    # A chart imported from SIE carries the company's real bank accounts ("1931 Nordnet") with no cash_accounts row
    # behind them. Handing one out as free is how a SEK företagskonto got proposed as someone else's brokerage account.
    await w.rows(held(1930))
    await w.chart(["1930", "1931", "1935"])
    assert await free(w, "SEK") == "1936"

  async def test_still_returns_the_currency_default_when_the_chart_holds_it(self, w: World) -> None:
    # 1930 exists in every chart; that must not push the SEK account into overflow when no PSD2 row claims it.
    await w.chart(["1930"])
    assert await free(w, "SEK") == "1930"

  async def test_falls_back_to_a_chart_occupied_slot_when_nothing_unnamed_is_left(self, w: World) -> None:
    await w.rows(held(1930))
    await w.chart([str(n) for n in range(1931, 1960)])
    assert await free(w, "SEK") == "1931"

  async def test_allocates_normally_when_the_chart_lookup_fails(self, w: World) -> None:
    await w.rows(held(1930))
    await w.chart(["1931"])
    async with hidden(w.session, "chart_of_accounts"):
      assert await free(w, "SEK") == "1931"


ONBOARDING_CASES = [
  pytest.param(
    [{"ledger_account": "1930", "bank_connection_id": None, "iban": None, "currency": "SEK"}],
    ["1930", "1940"],
    ["SEK"] * 4,
    [],
    id="four SEK accounts on a fresh company",
  ),
  pytest.param([], ["1930"], ["SEK", "SEK", "SEK", "EUR", "USD"], [], id="SEK accounts ahead of EUR and USD"),
  pytest.param(
    [{"ledger_account": "1930", "bank_connection_id": "conn-old", "currency": "SEK"}],
    ["1930", "1935"],
    ["SEK", "SEK", "GBP"],
    [],
    id="another bank on 1930 and a chart-named 1935",
  ),
  pytest.param(
    [{"ledger_account": "1930", "bank_connection_id": None, "iban": OTHER, "currency": "SEK"}],
    ["1930"],
    ["SEK", "EUR"],
    [OWN, "SE4550000000058398257467"],
    id="a manual 1930 of another bank account (crm#129)",
  ),
  pytest.param(
    [{"ledger_account": "1930", "bank_connection_id": None, "iban": OWN, "currency": "SEK"}],
    ["1930"],
    ["SEK"],
    ["SE45 5000 0000 0583 9825 7466"],
    id="a manual 1930 of the same bank account",
  ),
]


@pytest.mark.asyncio
class TestTheOnboardingPreviewHandsOutWhatTheServerWould:
  # The preview's choice goes to PATCH /accounts as an explicit mapping, so it must land where the callback's own
  # allocation (one find_free_ledger_account per account, earlier picks excluded) puts the same accounts.

  @pytest.mark.needs_stub("api.sie.service.allocate_ledgers")
  @pytest.mark.parametrize(("rows", "chart", "currencies", "ibans"), ONBOARDING_CASES)
  async def test_preview_matches_the_server(self, w: World, rows: list[dict[str, Any]], chart: list[str], currencies: list[str], ibans: list[str]) -> None:
    await w.rows(*rows)
    await w.chart(chart)
    exclude: set[str] = set()
    server: list[str] = []
    for i, currency in enumerate(currencies):
      ledger = await free(w, currency, exclude, iban=ibans[i] if i < len(ibans) else None)
      assert ledger, "no slot"
      exclude.add(ledger)
      server.append(ledger)

    claims = sie_service.ledger_claims(rows, "conn-new")
    ticked = [{"uid": f"a{i}", "currency": c, "iban": ibans[i] if i < len(ibans) else None} for i, c in enumerate(currencies)]
    preview = sie_service.allocate_ledgers(ticked, claims["used"], {}, claims["connected"], chart, claims["holders"])
    assert [preview[f"a{i}"] for i in range(len(currencies))] == server


class TestNormalizeIban:
  def test_strips_formatting_so_the_same_account_compares_equal(self) -> None:
    assert normalize_iban("SE45 5000 0000 0583 9825 7466") == "SE4550000000058398257466"
    assert normalize_iban("se4550000000058398257466") == "SE4550000000058398257466"
    assert normalize_iban(None) is None
    assert normalize_iban("   ") is None


IBAN = "SE4550000000058398257466"


@pytest.mark.asyncio
class TestResolvePsd2LedgerAccount:
  async def test_reuses_the_ledger_of_the_row_with_the_same_iban_instead_of_allocating(self, w: World, sync: Sync) -> None:
    # The reconnect case: the bank minted a new account uid (and possibly a whole new connection row), but it is the
    # same physical account.
    await w.rows({"id": "row-1", "ledger_account": "1930", "bank_connection_id": "conn-old", "iban": IBAN, "currency": "SEK"})
    assert await resolve(w, {"iban": IBAN, "currency": "SEK"}) == {"ledgerAccount": "1930", "reuseCashAccountId": "row-1", "source": "iban"}
    # No chart write: we are adopting an account that already exists.
    assert sync.calls == []

  async def test_matches_on_iban_across_formatting_differences(self, w: World) -> None:
    await w.rows({"id": "row-1", "ledger_account": "1941", "bank_connection_id": "conn-old", "iban": "SE45 5000 0000 0583 9825 7466", "currency": "eur"})
    resolved = await resolve(w, {"iban": "se4550000000058398257466", "currency": "EUR"})
    assert resolved is not None
    assert (resolved["ledgerAccount"], resolved["source"]) == ("1941", "iban")

  async def test_reuses_even_when_the_previous_holder_connection_is_still_active(self, w: World) -> None:
    # The bank killed the old session without telling us, so the old row still reads as a live claim. One IBAN is one
    # account: the connection that just authorized owns it.
    await w.connections({"conn-old": "active"})
    await w.rows({"id": "row-1", "ledger_account": "1930", "bank_connection_id": "conn-old", "iban": IBAN, "currency": "SEK"})
    resolved = await resolve(w, {"iban": IBAN, "currency": "SEK"})
    assert resolved is not None
    assert (resolved["ledgerAccount"], resolved["reuseCashAccountId"]) == ("1930", "row-1")

  async def test_allocates_when_the_iban_is_unknown(self, w: World, sync: Sync) -> None:
    await w.rows({"id": "row-1", "ledger_account": "1930", "bank_connection_id": "conn-1", "iban": "SE9999"})
    resolved = await resolve(w, {"iban": IBAN, "currency": "SEK"})
    assert resolved == {"ledgerAccount": "1931", "reuseCashAccountId": None, "source": "allocated"}

  async def test_allocates_when_the_iban_match_was_already_claimed_earlier_in_the_loop(self, w: World, sync: Sync) -> None:
    # Two accounts cannot share a ledger: the UNIQUE (company_id, ledger_account) constraint would reject the second.
    await w.rows({"id": "row-1", "ledger_account": "1930", "bank_connection_id": None, "iban": IBAN, "currency": "SEK"})
    resolved = await resolve(w, {"iban": IBAN, "currency": "SEK", "exclude": {"1930"}})
    assert resolved is not None
    assert resolved["source"] == "allocated"
    assert resolved["ledgerAccount"] != "1930"

  async def test_passes_the_iban_to_allocation_a_manual_1930_of_another_account_is_not_taken_over(self, w: World) -> None:
    # The callback and PATCH /accounts both land here for an unknown IBAN.
    await w.rows({"id": "row-other", "ledger_account": "1930", "bank_connection_id": None, "iban": OTHER, "currency": "SEK"})
    assert await resolve(w, {"iban": IBAN, "currency": "SEK", "prepareOnly": True}) == {
      "ledgerAccount": "1931",
      "reuseCashAccountId": None,
      "source": "allocated",
    }

  async def test_allocates_for_an_account_the_bank_gave_no_iban_for(self, w: World, sync: Sync) -> None:
    assert await resolve(w, {"iban": None, "currency": "SEK"}) == {"ledgerAccount": "1930", "reuseCashAccountId": None, "source": "allocated"}

  async def test_does_not_reuse_a_same_iban_row_in_another_currency(self, w: World, sync: Sync) -> None:
    await w.rows({"id": "row-sek", "ledger_account": "1930", "bank_connection_id": "conn-1", "iban": IBAN, "currency": "SEK"})
    resolved = await resolve(w, {"iban": IBAN, "currency": "EUR"})
    assert resolved is not None
    assert resolved["source"] == "allocated"
    assert resolved["reuseCashAccountId"] is None

  async def test_among_twin_rows_reuses_the_one_whose_ledger_has_posted_lines(self, w: World, user: User) -> None:
    # The overflow twin comes first from the read: the old first-hit lookup would have kept feeding 1931.
    await w.rows(
      {"id": "row-1931", "ledger_account": "1931", "bank_connection_id": "conn-1", "iban": IBAN, "is_primary": True, "created_at": "2026-01-01T00:00:00Z"},
      {"id": "row-1930", "ledger_account": "1930", "bank_connection_id": "conn-1", "iban": IBAN, "is_primary": False, "created_at": "2026-02-01T00:00:00Z"},
    )
    await posted_entry(w.session, w.company_id, user, [("1930", 500, 0), ("6200", 0, 500)])
    assert await resolve(w, {"iban": IBAN, "currency": "SEK"}) == {"ledgerAccount": "1930", "reuseCashAccountId": "row-1930", "source": "iban"}

  async def test_among_twin_rows_split_across_two_posted_ledgers_falls_back_to_the_primary_row(self, w: World, user: User) -> None:
    await w.rows(
      {"id": "row-1931", "ledger_account": "1931", "bank_connection_id": "conn-1", "iban": IBAN, "is_primary": False, "created_at": "2026-01-01T00:00:00Z"},
      {"id": "row-1930", "ledger_account": "1930", "bank_connection_id": "conn-1", "iban": IBAN, "is_primary": True, "created_at": "2026-02-01T00:00:00Z"},
    )
    await posted_entry(w.session, w.company_id, user, [("1930", 500, 0), ("1931", 0, 500)])
    resolved = await resolve(w, {"iban": IBAN, "currency": "SEK"})
    assert resolved is not None
    assert resolved["reuseCashAccountId"] == "row-1930"


def keeper_row(id_: str, ledger: str, is_primary: bool, created_at: str) -> dict[str, Any]:
  return {"id": id_, "ledger_account": ledger, "is_primary": is_primary, "created_at": created_at}


A = keeper_row("a", "1930", False, "2026-02-01T00:00:00Z")
B = keeper_row("b", "1931", True, "2026-03-01T00:00:00Z")
C = keeper_row("c", "1932", False, "2026-01-01T00:00:00Z")


class TestPickKeeper:
  def test_keeps_the_row_whose_ledger_has_posted_lines_over_primary_and_age(self) -> None:
    assert pick_keeper([B, C, A], {"1930"})["id"] == "a"  # type: ignore[index]

  def test_falls_back_to_the_primary_row_then_to_the_oldest(self) -> None:
    assert pick_keeper([A, B, C], set())["id"] == "b"  # type: ignore[index]
    assert pick_keeper([A, C], set())["id"] == "c"  # type: ignore[index]

  def test_breaks_a_created_at_tie_by_id_whatever_order_the_rows_arrive_in(self) -> None:
    x = keeper_row("x", "1935", False, "2026-01-01T00:00:00Z")
    assert pick_keeper([x, C], set())["id"] == "c"  # type: ignore[index]
    assert pick_keeper([C, x], set())["id"] == "c"  # type: ignore[index]

  def test_returns_null_when_more_than_one_ledger_has_posted_lines(self) -> None:
    assert pick_keeper([A, B], {"1930", "1931"}) is None


KEYS = {"a": "SE1|SEK", "b": "SE1|SEK", "c": "SE2|SEK"}


class TestSameCashAccount:
  def test_matches_the_same_row_iban_twins_and_a_null_on_either_side(self) -> None:
    assert same_cash_account("a", "a", KEYS) is True
    assert same_cash_account("a", "b", KEYS) is True
    assert same_cash_account(None, "c", KEYS) is True
    assert same_cash_account("c", None, KEYS) is True

  def test_never_matches_different_accounts_or_two_rows_without_a_physical_key(self) -> None:
    assert same_cash_account("a", "c", KEYS) is False
    assert same_cash_account("a", "manual-1", KEYS) is False
    assert same_cash_account("manual-1", "manual-2", KEYS) is False


UPSERT_INPUT = {
  "bank_connection_id": "conn-new",
  "external_uid": "uid-1",
  "currency": "SEK",
  "ledger_account": "1930",
  "reuse_cash_account_id": "keeper",
  "expected_session_id": "current-session",
}


class Promote:
  """The promote_psd2_cash_account port: calls recorded, answering `data` or raising `error`."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch, data: Any = None, error: BaseException | None = None) -> None:
    self.calls: list[tuple[Any, Any]] = []

    async def promote(session: Any, company_id: Any, payload: Any, retire: Any = ()) -> Any:
      self.calls.append((company_id, payload))
      if error is not None:
        raise error
      return data

    monkeypatch.setattr(psd2, "promote_psd2_cash_account", promote)


@pytest.mark.asyncio
class TestUpsertFromPsd2:
  # Database promotion invariants and races live in the cash-account-promotion pg suite.

  async def test_uses_the_atomic_promotion_boundary_for_the_company_and_reviewed_identity(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    promote = Promote(monkeypatch, {"cashAccountId": "keeper"})
    async with statements(w.session) as seen:
      await upsert_from_psd2(w.session, "company", UPSERT_INPUT)
    assert promote.calls == [("company", UPSERT_INPUT)]
    # No table read or write of its own: only the savepoint around the promotion.
    assert [s for s in seen if "SAVEPOINT" not in s.upper()] == []

  async def test_propagates_a_conflict_without_falling_back_to_independent_writes(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    Promote(monkeypatch, error=CashAccountRpcError("session changed", "PT409"))
    async with statements(w.session) as seen:
      with pytest.raises(CashAccountServiceError) as raised:
        await upsert_from_psd2(w.session, "company", UPSERT_INPUT)
    assert str(raised.value) == "cash_accounts upsert failed: session changed"
    assert raised.value.code == "PT409"  # type: ignore[attr-defined]
    assert [s for s in seen if "SAVEPOINT" not in s.upper()] == []

  @pytest.mark.parametrize("data", [None, {}, {"cashAccountId": ""}])
  async def test_rejects_a_missing_acknowledgement(self, w: World, monkeypatch: pytest.MonkeyPatch, data: Any) -> None:
    Promote(monkeypatch, data)
    with pytest.raises(CashAccountServiceError, match="missing promotion acknowledgement"):
      await upsert_from_psd2(w.session, "company", UPSERT_INPUT)


async def cash_rows(w: World) -> list[dict[str, Any]]:
  return [dict(r) for r in (await w.session.execute(text("SELECT * FROM cash_accounts WHERE company_id = :c"), {"c": w.company_id})).mappings()]


def updates(seen: list[str]) -> list[str]:
  return [s for s in seen if s.lstrip().upper().startswith("UPDATE")]


def inserts(seen: list[str]) -> list[str]:
  return [s for s in seen if s.lstrip().upper().startswith("INSERT")]


@asynccontextmanager
async def skipped_updates(session: AsyncSession) -> AsyncIterator[None]:
  """The guarded re-enable UPDATE matches no row: a BEFORE UPDATE trigger that skips it (a bank connection claimed the
  row between the read and the write)."""
  fn = f"skip_{uuid4().hex[:12]}"
  await session.execute(text(f"CREATE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$"))
  await session.execute(text(f"CREATE TRIGGER {fn} BEFORE UPDATE ON cash_accounts FOR EACH ROW EXECUTE FUNCTION {fn}()"))
  try:
    yield
  finally:
    await session.execute(text(f"DROP TRIGGER IF EXISTS {fn} ON cash_accounts"))
    await session.execute(text(f"DROP FUNCTION IF EXISTS {fn}()"))


def lose_the_race(monkeypatch: pytest.MonkeyPatch, w: World, winner_currency: str | None) -> None:
  """A concurrent create lands the winner's row on the ledger between the lookup and our INSERT, which then fails
  with 23505 on (company_id, ledger_account)."""
  real = cash_service._insert_manual_row

  async def racing(session: AsyncSession, company_id: Any, ledger_account: str, currency: str, name: str) -> Any:
    await w.row(id="ca-winner", ledger_account=ledger_account, bank_connection_id=None, currency=winner_currency or currency)
    return await real(session, company_id, ledger_account, currency, name)

  monkeypatch.setattr(cash_service, "_insert_manual_row", racing)


EUR_ON_1948 = {"ledger_account": "1948", "account_currency": "EUR", "currency": "GBP"}


@pytest.mark.asyncio
class TestFindCashAccountCurrencyMismatch:
  # The read a door makes before it stages a row (gnubok_create_transactions), so the refusal ensure_manual_cash_account
  # gives at approval is said first.
  async def test_answers_the_refusal_for_a_row_in_another_currency_writing_nothing(self, w: World) -> None:
    await w.rows({"id": "ca-eur", "ledger_account": "1948", "currency": "EUR", "bank_connection_id": None})
    async with statements(w.session) as seen:
      mismatch = await find_cash_account_currency_mismatch(w.session, w.company_id, "1948", "GBP")
    assert mismatch is not None
    assert (mismatch.code, mismatch.details) == ("CASH_ACCOUNT_CURRENCY_MISMATCH", EUR_ON_1948)  # type: ignore[attr-defined]
    assert (inserts(seen), updates(seen)) == ([], [])

  async def test_answers_null_for_the_row_currency_a_ledger_without_an_account_and_a_failed_read(self, w: World) -> None:
    await w.rows({"id": "ca-eur", "ledger_account": "1948", "currency": "EUR", "bank_connection_id": None})
    assert await find_cash_account_currency_mismatch(w.session, w.company_id, "1948", "eur") is None
    assert await find_cash_account_currency_mismatch(w.session, w.company_id, "1949", "GBP") is None
    async with hidden(w.session, "cash_accounts"):
      assert await find_cash_account_currency_mismatch(w.session, w.company_id, "1948", "GBP") is None


@pytest.mark.asyncio
class TestEnsureManualCashAccount:
  # A company that disabled an account as unused and then puts transactions on its ledger again (bank-file import,
  # create_transactions, Stripe sync) is using it: binding the rows to a hidden account would recreate the state the
  # disable guard refuses, so the account comes back on (desk crm#59).

  async def test_re_enables_a_disabled_account_no_bank_connection_holds_and_binds_to_it(self, w: World) -> None:
    await w.rows({"id": "ca-1", "ledger_account": "1930", "currency": "SEK", "enabled": False, "bank_connection_id": None})
    async with statements(w.session) as seen:
      assert await ensure_manual_cash_account(w.session, w.company_id, "1930", "SEK") == w.id("ca-1")
    assert len(updates(seen)) == 1
    assert "SET enabled = true" in updates(seen)[0]
    assert inserts(seen) == []
    assert [r["enabled"] for r in await cash_rows(w)] == [True]

  async def test_leaves_a_disabled_account_a_bank_connection_holds_alone(self, w: World) -> None:
    await w.rows({"id": "ca-1", "ledger_account": "1930", "currency": "SEK", "enabled": False, "bank_connection_id": "conn-1"})
    async with statements(w.session) as seen:
      assert await ensure_manual_cash_account(w.session, w.company_id, "1930", "SEK") == w.id("ca-1")
    assert updates(seen) == []

  async def test_does_not_write_to_an_account_that_is_already_enabled(self, w: World) -> None:
    await w.rows({"id": "ca-1", "ledger_account": "1930", "currency": "SEK", "enabled": True, "bank_connection_id": None})
    async with statements(w.session) as seen:
      await ensure_manual_cash_account(w.session, w.company_id, "1930", "SEK")
    assert updates(seen) == []

  async def test_refuses_a_currency_mismatch_before_re_enabling_anything(self, w: World) -> None:
    await w.rows({"id": "ca-1", "ledger_account": "1930", "currency": "USD", "enabled": False, "bank_connection_id": None})
    async with statements(w.session) as seen:
      with pytest.raises(CashAccountServiceError, match="denominated in USD"):
        await ensure_manual_cash_account(w.session, w.company_id, "1930", "SEK")
    assert updates(seen) == []

  async def test_refuses_to_turn_an_invoice_payee_back_on_and_writes_nothing(self, w: World) -> None:
    # Swedish compliance review: enabled is one of isUsableInvoicePayee's conditions and the toggle is owner/admin. A
    # payee may have been turned off because its printed details are stale; an import must not put them back on
    # customer invoices.
    await w.rows({"id": "ca-1", "ledger_account": "1930", "currency": "SEK", "enabled": False, "bank_connection_id": None, "invoice_payee": True})
    async with statements(w.session) as seen:
      with pytest.raises(CashAccountServiceError) as raised:
        await ensure_manual_cash_account(w.session, w.company_id, "1930", "SEK")
    assert raised.value.code == "CASH_ACCOUNT_DISABLED_PAYEE"  # type: ignore[attr-defined]
    # A caller answers it as a refusal; a failure stays a failure.
    assert is_cash_account_disabled_payee(raised.value) is True
    assert is_cash_account_disabled_payee(Exception("ensureManualCashAccount lookup failed: timeout")) is False
    assert updates(seen) == []
    assert inserts(seen) == []

  async def test_fails_closed_when_the_re_enable_matches_no_row(self, w: World) -> None:
    # The guarded UPDATE can match nothing when a bank connection claims the row between the read and the write.
    # That is not a success.
    await w.rows({"id": "ca-1", "ledger_account": "1930", "currency": "SEK", "enabled": False, "bank_connection_id": None})
    async with skipped_updates(w.session):
      with pytest.raises(CashAccountServiceError, match="account changed while it was being turned back on"):
        await ensure_manual_cash_account(w.session, w.company_id, "1930", "SEK")

  async def test_fails_loudly_when_the_re_enable_write_fails_instead_of_binding_to_a_hidden_account(self, w: World) -> None:
    await w.rows({"id": "ca-1", "ledger_account": "1930", "currency": "SEK", "enabled": False, "bank_connection_id": None})
    async with refuse(w.session, "cash_accounts", "UPDATE", message="rls denied"):
      with pytest.raises(CashAccountServiceError, match="re-enable failed: rls denied"):
        await ensure_manual_cash_account(w.session, w.company_id, "1930", "SEK")

  async def test_returns_the_existing_row_id_without_inserting_when_the_currency_matches(self, w: World) -> None:
    await w.rows({"id": "ca-1", "ledger_account": "1935", "currency": "SEK", "bank_connection_id": None})
    async with statements(w.session) as seen:
      assert await ensure_manual_cash_account(w.session, w.company_id, "1935", "sek") == w.id("ca-1")
    assert inserts(seen) == []

  async def test_throws_when_the_existing_row_is_a_different_currency(self, w: World) -> None:
    await w.rows({"id": "ca-usd", "ledger_account": "1935", "currency": "USD", "bank_connection_id": None})
    async with statements(w.session) as seen:
      with pytest.raises(CashAccountServiceError, match="denominated in USD, not SEK"):
        await ensure_manual_cash_account(w.session, w.company_id, "1935", "SEK")
    assert inserts(seen) == []

  async def test_refuses_the_different_currency_naming_the_ledger_and_both_currencies(self, w: World) -> None:
    await w.rows({"id": "ca-eur", "ledger_account": "1948", "currency": "EUR", "bank_connection_id": None})
    with pytest.raises(CashAccountServiceError) as raised:
      await ensure_manual_cash_account(w.session, w.company_id, "1948", "gbp")
    assert is_cash_account_currency_mismatch(raised.value) is True
    assert (raised.value.code, raised.value.details) == ("CASH_ACCOUNT_CURRENCY_MISMATCH", EUR_ON_1948)  # type: ignore[attr-defined]

  async def test_creates_a_manual_row_when_none_exists(self, w: World) -> None:
    new_id = await ensure_manual_cash_account(w.session, w.company_id, "1935", "sek")
    rows = await cash_rows(w)
    assert len(rows) == 1
    created = rows[0]
    assert str(created["id"]) == new_id
    assert (created["company_id"], created["ledger_account"], created["currency"], created["source"], created["is_primary"], created["enabled"]) == (
      w.company_id,
      "1935",
      "SEK",
      "manual",
      False,
      True,
    )
    assert created["name"] == "Bankkonto SEK"

  async def test_re_reads_the_winner_on_a_23505_race_instead_of_throwing(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    lose_the_race(monkeypatch, w, None)
    assert await ensure_manual_cash_account(w.session, w.company_id, "1935", "SEK") == w.id("ca-winner")

  async def test_applies_the_currency_check_to_the_winner_of_a_23505_race_too(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    lose_the_race(monkeypatch, w, "EUR")
    with pytest.raises(CashAccountServiceError, match="denominated in EUR, not SEK"):
      await ensure_manual_cash_account(w.session, w.company_id, "1935", "SEK")

  async def test_throws_on_a_non_race_insert_failure(self, w: World) -> None:
    async with refuse(w.session, "cash_accounts", "INSERT", message="boom"):
      with pytest.raises(CashAccountServiceError, match="boom"):
        await ensure_manual_cash_account(w.session, w.company_id, "1935", "SEK")
