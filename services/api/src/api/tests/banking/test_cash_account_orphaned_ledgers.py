"""Port of src/lib/cash-accounts/__tests__/orphaned-ledgers.test.ts (60 cases): the issue #1643 helpers that keep
orphaned cash_accounts rows (leftovers of a broken bank reconnect) out of counter-account proposals, and let a
transaction stranded on an orphan match or link against the live ledger of the same physical account (by IBAN).
The functions were ported early by banking.api.01/.02 (api.cash_accounts.service).

The TS queued the company's cash_accounts rows and the connection statuses; here they are real rows (cash_world.World,
labels kept). A queued `{ error }` on the row read is the table being unreadable (cash_world.hidden); "does not touch
the database" and the read-count assertions count the statements the session sends (cash_world.statements)."""

from collections.abc import Set as AbstractSet
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.cash_accounts.service import (
  describe_cash_account_siblings,
  find_orphaned_counter_ledger,
  find_pairable_cash_account_by_iban,
  guard_booked_counter_lines,
  guard_counter_legs,
  load_counter_leg_topology,
  should_repoint_to_sibling,
)
from api.models.user import User
from api.tests.banking.cash_world import IBAN, World, hidden, statements
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

OTHER = "SE1112223334445556667778"


def row(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "ca-1",
    "ledger_account": "1930",
    "bank_connection_id": "conn-live",
    "iban": IBAN,
    "enabled": True,
    "is_primary": False,
    "currency": "SEK",
    **overrides,
  }


def mapping(debit: str, credit: str) -> dict[str, Any]:
  return {
    "rule": None,
    "debit_account": debit,
    "credit_account": credit,
    "risk_level": "LOW",
    "confidence": 0.9,
    "requires_review": False,
    "default_private": False,
    "vat_lines": [],
    "description": "test",
  }


@pytest_asyncio.fixture
async def w(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user.id)


async def given(w: World, rows: list[dict[str, Any]], statuses: dict[str, str] | None = None) -> None:
  await w.connections(statuses or {})
  await w.rows(*rows)


async def orphaned_ledgers(w: World) -> AbstractSet[str]:
  """The orphan set the live readers use (load_counter_leg_topology)."""
  topology = await load_counter_leg_topology(w.session, w.company_id)
  return topology.orphaned if topology else set()


async def siblings_of(w: World, cash_account_id: str) -> list[dict[str, Any]]:
  """The sibling rows the live readers use (describe_cash_account_siblings)."""
  described = await describe_cash_account_siblings(w.session, w.company_id, cash_account_id)
  return described["siblings"] if described else []


def labelled(w: World, siblings: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [{**s, "id": w.label(s["id"])} for s in siblings]


@pytest.mark.asyncio
class TestOrphanedCounterLedgers:
  async def test_flags_a_revoked_held_twin_of_an_actively_connected_row(self, w: World) -> None:
    await given(
      w,
      [row(id="ca-live", ledger_account="1940", bank_connection_id="conn-live"), row(id="ca-orphan", ledger_account="1931", bank_connection_id="conn-old")],
      {"conn-live": "active", "conn-old": "revoked"},
    )
    orphaned = await orphaned_ledgers(w)
    assert "1931" in orphaned
    assert "1940" not in orphaned

  async def test_does_not_flag_a_revoked_held_row_without_a_live_twin(self, w: World) -> None:
    # Prod shape: the company's only 1930 on a bank-side revoked connection (never demoted), or two distinct real
    # accounts on one revoked connection. Both are accounts the user still tracks, not junk.
    await given(
      w,
      [
        row(id="ca-1930", ledger_account="1930", bank_connection_id="conn-old"),
        row(id="ca-1940", ledger_account="1940", bank_connection_id="conn-old", iban=OTHER),
      ],
      {"conn-old": "revoked"},
    )
    assert len(await orphaned_ledgers(w)) == 0

  async def test_flags_a_demoted_to_manual_twin_whose_iban_belongs_to_an_actively_connected_row(self, w: World) -> None:
    await given(
      w,
      [
        row(id="ca-live", ledger_account="1940", bank_connection_id="conn-live"),
        # Demoted by upsertFromPsd2: connection released, IBAN kept.
        row(id="ca-orphan", ledger_account="1931", bank_connection_id=None),
      ],
      {"conn-live": "active"},
    )
    assert "1931" in await orphaned_ledgers(w)

  async def test_flags_an_expired_connection_twin_of_an_actively_connected_row(self, w: World) -> None:
    await given(
      w,
      [
        row(id="ca-live", ledger_account="1940", bank_connection_id="conn-live"),
        row(id="ca-expired", ledger_account="1931", bank_connection_id="conn-expired"),
      ],
      {"conn-live": "active", "conn-expired": "expired"},
    )
    orphaned = await orphaned_ledgers(w)
    assert "1931" in orphaned
    assert "1940" not in orphaned

  async def test_does_not_flag_a_lone_expired_connection(self, w: World) -> None:
    await given(w, [row(id="ca-expired", ledger_account="1930", bank_connection_id="conn-expired")], {"conn-expired": "expired"})
    assert len(await orphaned_ledgers(w)) == 0

  async def test_does_not_flag_a_manual_account_without_a_live_iban_twin(self, w: World) -> None:
    await given(
      w,
      [
        row(id="ca-live", ledger_account="1930", bank_connection_id="conn-live", iban=IBAN),
        # A genuinely manual account (CSV-imported savings, own IBAN): legit.
        row(id="ca-manual", ledger_account="1940", bank_connection_id=None, iban=OTHER),
        row(id="ca-kassa", ledger_account="1910", bank_connection_id=None, iban=None),
      ],
      {"conn-live": "active"},
    )
    assert len(await orphaned_ledgers(w)) == 0

  async def test_returns_an_empty_set_on_lookup_failure(self, w: World) -> None:
    await given(w, [row(id="ca-orphan", ledger_account="1931", bank_connection_id=None), row(id="ca-live", ledger_account="1940")], {"conn-live": "active"})
    async with hidden(w.session, "cash_accounts"):
      assert len(await orphaned_ledgers(w)) == 0

  async def test_does_not_flag_another_currency_pocket_of_a_live_row_that_shares_its_iban(self, w: World) -> None:
    # Two pockets on one IBAN were demoted by a disconnect; the reconnect picked only the SEK pocket, so 1935 is live
    # and the GBP pocket 1937 is still a manual row carrying the same IBAN. It is a distinct account.
    await given(
      w,
      [
        row(id="ca-sek", ledger_account="1935", currency="SEK", bank_connection_id="conn-live"),
        row(id="ca-gbp", ledger_account="1937", currency="GBP", bank_connection_id=None),
      ],
      {"conn-live": "active"},
    )
    assert len(await orphaned_ledgers(w)) == 0


class TestFindOrphanedCounterLedger:
  def test_returns_the_first_non_settlement_19xx_account_in_the_orphaned_set(self) -> None:
    assert find_orphaned_counter_ledger(["1940", "1931"], "1940", {"1931"}) == "1931"

  def test_exempts_the_settlement_account_itself(self) -> None:
    # A transaction stranded on the orphan still settles there: only the COUNTER position is forbidden.
    assert find_orphaned_counter_ledger(["1931", "8311"], "1931", {"1931"}) is None

  def test_ignores_non_cash_accounts_and_clean_cash_accounts(self) -> None:
    assert find_orphaned_counter_ledger(["3001", "2611", "1940"], "1930", {"1931"}) is None


@pytest.mark.asyncio
class TestSiblingRows:
  async def test_returns_the_same_currency_sibling_rows_with_id_ledger_currency_and_liveness(self, w: World) -> None:
    await given(
      w,
      [
        row(id="ca-orphan", ledger_account="1931", bank_connection_id=None),
        row(id="ca-live", ledger_account="1940", iban="SE45 5000 0000 0583 9825 7466", bank_connection_id="conn-live"),
        # Same IBAN, other currency: a pocket of a multi-currency account, not a sibling.
        row(id="ca-eur", ledger_account="1932", currency="EUR", bank_connection_id="conn-live"),
        row(id="ca-other", ledger_account="1935", iban=OTHER),
      ],
      {"conn-live": "active"},
    )
    siblings = await siblings_of(w, w.id("ca-orphan"))
    assert labelled(w, siblings) == [{"id": "ca-live", "ledger_account": "1940", "currency": "SEK", "live": True, "released": False}]

  async def test_returns_an_empty_list_on_a_lookup_failure(self, w: World) -> None:
    await given(w, [row(id="ca-orphan", ledger_account="1931", bank_connection_id=None), row(id="ca-live", ledger_account="1940")], {"conn-live": "active"})
    async with hidden(w.session, "cash_accounts"):
      assert await siblings_of(w, w.id("ca-orphan")) == []


@pytest.mark.asyncio
class TestSameConnectionReRegistrationTwins:
  async def test_keeps_two_enabled_rows_on_one_active_connection_sharing_iban_and_currency_both_live(self, w: World) -> None:
    # The bank re-registered the account under a new external_uid, so two enabled rows sit on the same active
    # connection. No liveness signal has held up on prod, so the rows are not ranked: both stay live.
    await given(
      w,
      [
        row(id="ca-old", ledger_account="1930", external_uid="uid-old"),
        row(id="ca-new", ledger_account="1931", external_uid="uid-new"),
      ],
      {"conn-live": "active"},
    )
    assert len(await orphaned_ledgers(w)) == 0

    await w.row(**row(id="ca-savings", ledger_account="1940", external_uid="uid-savings", iban=OTHER))
    paired = await find_pairable_cash_account_by_iban(w.session, w.company_id, IBAN, {"excludeCashAccountId": w.id("ca-savings")})
    assert paired is None


@pytest.mark.asyncio
class TestDescribeCashAccountSiblings:
  async def test_never_lists_a_disabled_row_as_a_sibling(self, w: World) -> None:
    await given(
      w,
      [
        row(id="ca-released", ledger_account="1931", bank_connection_id=None),
        row(id="ca-disabled", ledger_account="1930", enabled=False, bank_connection_id=None),
      ],
    )
    described = await describe_cash_account_siblings(w.session, w.company_id, w.id("ca-released"))
    assert described is not None
    assert described["siblings"] == []

  async def test_reports_the_own_row_as_not_live_when_its_connection_is_revoked(self, w: World) -> None:
    await given(
      w,
      [row(id="ca-orphan", ledger_account="1931", bank_connection_id="conn-old"), row(id="ca-live", ledger_account="1940", bank_connection_id="conn-live")],
      {"conn-old": "revoked", "conn-live": "active"},
    )
    described = await describe_cash_account_siblings(w.session, w.company_id, w.id("ca-orphan"))
    assert described is not None
    assert labelled(w, [described["own"]]) == [{"id": "ca-orphan", "ledger_account": "1931", "currency": "SEK", "live": False, "released": True}]
    assert labelled(w, described["siblings"]) == [{"id": "ca-live", "ledger_account": "1940", "currency": "SEK", "live": True, "released": False}]

  async def test_reports_an_expired_connection_row_as_neither_live_nor_released(self, w: World) -> None:
    await given(
      w,
      [row(id="ca-expired", ledger_account="1930", bank_connection_id="conn-expired"), row(id="ca-manual", ledger_account="1931", bank_connection_id=None)],
      {"conn-expired": "expired"},
    )
    described = await describe_cash_account_siblings(w.session, w.company_id, w.id("ca-expired"))
    assert described is not None
    assert labelled(w, [described["own"]]) == [{"id": "ca-expired", "ledger_account": "1930", "currency": "SEK", "live": False, "released": False}]
    assert labelled(w, described["siblings"]) == [{"id": "ca-manual", "ledger_account": "1931", "currency": "SEK", "live": False, "released": True}]


def sib(**overrides: Any) -> dict[str, Any]:
  return {"id": "ca-sib", "ledger_account": "1931", "currency": "SEK", "live": False, "released": True, **overrides}


def own(**overrides: Any) -> dict[str, Any]:
  return {"id": "ca-own", "ledger_account": "1930", "currency": "SEK", "live": False, "released": False, **overrides}


class TestShouldRepointToSibling:
  def test_always_moves_onto_a_live_sibling(self) -> None:
    sibling = sib(live=True, released=False)
    assert should_repoint_to_sibling({"own": own(live=True), "siblings": [sibling]}, sibling) is True

  def test_moves_onto_a_dead_sibling_only_when_the_own_holder_is_gone_and_no_sibling_is_live(self) -> None:
    dead = sib()
    assert should_repoint_to_sibling({"own": own(released=True), "siblings": [dead]}, dead) is True
    live = sib(id="ca-live", live=True, released=False)
    assert should_repoint_to_sibling({"own": own(released=True), "siblings": [dead, live]}, dead) is False

  def test_never_moves_an_expired_error_pending_own_row_onto_a_dead_sibling(self) -> None:
    dead = sib()
    assert should_repoint_to_sibling({"own": own(), "siblings": [dead]}, dead) is False

  def test_never_moves_a_live_own_row_onto_a_dead_sibling(self) -> None:
    dead = sib()
    assert should_repoint_to_sibling({"own": own(live=True), "siblings": [dead]}, dead) is False


@pytest.mark.asyncio
class TestSiblingLedgers:
  async def test_returns_the_other_ledgers_sharing_the_rows_iban_normalized(self, w: World) -> None:
    await given(
      w,
      [
        # Own row: orphan on 1931 with a spaced IBAN variant.
        row(id="ca-orphan", ledger_account="1931", iban="SE45 5000 0000 0583 9825 7466", bank_connection_id=None),
        row(id="ca-live", ledger_account="1940", bank_connection_id="conn-live"),
        row(id="ca-other", ledger_account="1935", iban=OTHER),
      ],
      {"conn-live": "active"},
    )
    assert [r["ledger_account"] for r in await siblings_of(w, w.id("ca-orphan"))] == ["1940"]

  async def test_returns_an_empty_list_for_a_row_without_an_iban(self, w: World) -> None:
    await given(w, [row(id="ca-kassa", ledger_account="1910", iban=None, bank_connection_id=None)])
    assert [r["ledger_account"] for r in await siblings_of(w, w.id("ca-kassa"))] == []

  async def test_returns_an_empty_list_when_the_row_cannot_be_found(self, w: World) -> None:
    assert [r["ledger_account"] for r in await siblings_of(w, w.id("missing"))] == []


async def pairable(w: World, exclude: str | None = None) -> Any:
  opts = {"excludeCashAccountId": w.id(exclude)} if exclude else None
  found = await find_pairable_cash_account_by_iban(w.session, w.company_id, IBAN, opts)
  return None if found is None else {**found, "id": w.label(found["id"])}


@pytest.mark.asyncio
class TestFindPairableCashAccountByIban:
  async def test_prefers_the_actively_connected_row_and_drops_orphans(self, w: World) -> None:
    await given(
      w,
      [row(id="ca-orphan", ledger_account="1931", bank_connection_id="conn-old"), row(id="ca-live", ledger_account="1940", bank_connection_id="conn-new")],
      {"conn-old": "revoked", "conn-new": "active"},
    )
    assert (await pairable(w))["id"] == "ca-live"

  async def test_drops_a_demoted_to_manual_twin_of_the_live_row(self, w: World) -> None:
    await given(
      w,
      [row(id="ca-orphan", ledger_account="1931", bank_connection_id=None), row(id="ca-live", ledger_account="1940", bank_connection_id="conn-new")],
      {"conn-new": "active"},
    )
    assert (await pairable(w))["id"] == "ca-live"

  async def test_drops_an_expired_connection_twin_of_the_live_row(self, w: World) -> None:
    await given(
      w,
      [row(id="ca-expired", ledger_account="1931", bank_connection_id="conn-expired"), row(id="ca-live", ledger_account="1940", bank_connection_id="conn-new")],
      {"conn-expired": "expired", "conn-new": "active"},
    )
    assert (await pairable(w))["id"] == "ca-live"

  async def test_still_pairs_with_a_lone_expired_connection(self, w: World) -> None:
    await given(w, [row(id="ca-expired", ledger_account="1940", bank_connection_id="conn-expired")], {"conn-expired": "expired"})
    assert (await pairable(w))["id"] == "ca-expired"

  async def test_still_pairs_with_a_revoked_held_row_that_has_no_live_twin(self, w: World) -> None:
    await given(
      w,
      [
        row(id="ca-new", ledger_account="1940", bank_connection_id="conn-live", iban=OTHER),
        row(id="ca-old", ledger_account="1930", bank_connection_id="conn-old", iban=IBAN),
      ],
      {"conn-live": "active", "conn-old": "revoked"},
    )
    assert (await pairable(w, "ca-new"))["ledger_account"] == "1930"

  async def test_excludes_the_requested_cash_account_id(self, w: World) -> None:
    await given(w, [row(id="ca-own", ledger_account="1931")], {"conn-live": "active"})
    assert await pairable(w, "ca-own") is None

  async def test_returns_null_for_the_own_iban_when_two_active_same_currency_rows_share_it(self, w: World) -> None:
    # Both rows enabled, both on the same active connection: the shape a duplicate reconnect row leaves behind.
    await given(w, [row(id="ca-1930", ledger_account="1930"), row(id="ca-1931", ledger_account="1931")], {"conn-live": "active"})
    assert await pairable(w, "ca-1930") is None

  async def test_returns_null_for_the_own_iban_when_the_twin_is_the_live_row_and_the_own_row_is_a_demoted_orphan(self, w: World) -> None:
    await given(
      w,
      [row(id="ca-orphan", ledger_account="1931", bank_connection_id=None), row(id="ca-live", ledger_account="1940", bank_connection_id="conn-live")],
      {"conn-live": "active"},
    )
    assert await pairable(w, "ca-orphan") is None

  async def test_pairs_an_own_iban_counterparty_with_the_single_other_currency_pocket(self, w: World) -> None:
    await given(w, [row(id="ca-sek", ledger_account="1935", currency="SEK"), row(id="ca-gbp", ledger_account="1937", currency="GBP")], {"conn-live": "active"})
    assert (await pairable(w, "ca-sek"))["id"] == "ca-gbp"

  async def test_returns_null_when_several_candidates_in_different_currencies_survive(self, w: World) -> None:
    await given(
      w,
      [
        row(id="ca-sek", ledger_account="1931", currency="SEK"),
        row(id="ca-eur", ledger_account="1932", currency="EUR"),
        row(id="ca-usd", ledger_account="1933", currency="USD"),
      ],
      {"conn-live": "active"},
    )
    assert await pairable(w, "ca-sek") is None

  async def test_returns_null_when_only_disabled_rows_carry_the_iban(self, w: World) -> None:
    await given(w, [row(id="ca-disabled", enabled=False)], {"conn-live": "active"})
    assert await pairable(w) is None


async def guard(w: World, debit: str, credit: str, settlement: str, settlement_id: str) -> dict[str, Any]:
  return await guard_counter_legs(w.session, w.company_id, mapping(debit, credit), settlement, w.id(settlement_id))


@pytest.mark.asyncio
class TestGuardCounterLegs:
  async def test_does_not_touch_the_database_when_no_non_settlement_19xx_leg_is_present(self, w: World) -> None:
    async with statements(w.session) as seen:
      result = await guard(w, "5010", "1940", "1940", "ca-live")
    assert result["refusedLedger"] is None
    assert seen == []

  async def test_rewrites_a_learned_bank_leg_on_a_twin_ledger_to_the_settlement_account_instead_of_refusing(self, w: World) -> None:
    # Template learned as 5010 / 1931 while the account sat on 1931; the transaction now settles on the live 1940 row
    # of the same IBAN.
    await given(
      w,
      [row(id="ca-live", ledger_account="1940", bank_connection_id="conn-live"), row(id="ca-orphan", ledger_account="1931", bank_connection_id=None)],
      {"conn-live": "active"},
    )
    result = await guard(w, "5010", "1931", "1940", "ca-live")
    assert result["refusedLedger"] is None
    assert result["mappingResult"]["debit_account"] == "5010"
    assert result["mappingResult"]["credit_account"] == "1940"

  async def test_refuses_a_twin_of_the_settlement_account_as_counter_even_when_both_rows_are_active(self, w: World) -> None:
    await given(w, [row(id="ca-1930", ledger_account="1930"), row(id="ca-1931", ledger_account="1931")], {"conn-live": "active"})
    # Interest proposed as a "transfer" 1930 / 1931: both legs are the same physical account, nothing reaches the P&L.
    assert (await guard(w, "1930", "1931", "1930", "ca-1930"))["refusedLedger"] == "1931"

  async def test_refuses_a_transfer_to_the_live_twin_from_a_transaction_stranded_on_the_orphan_row(self, w: World) -> None:
    await given(
      w,
      [row(id="ca-orphan", ledger_account="1931", bank_connection_id=None), row(id="ca-live", ledger_account="1940", bank_connection_id="conn-live")],
      {"conn-live": "active"},
    )
    assert (await guard(w, "1940", "1931", "1931", "ca-orphan"))["refusedLedger"] == "1940"

  async def test_leaves_another_currency_pocket_of_the_same_iban_alone(self, w: World) -> None:
    await given(w, [row(id="ca-sek", ledger_account="1935", currency="SEK"), row(id="ca-gbp", ledger_account="1937", currency="GBP")], {"conn-live": "active"})
    result = await guard(w, "1937", "1935", "1935", "ca-sek")
    assert result["refusedLedger"] is None
    assert result["mappingResult"]["debit_account"] == "1937"
    # The GBP pocket's line is booked in kronor: the door says so.
    assert result["currencyLegs"] == [{"account_number": "1937", "currency": "GBP"}]

  async def test_names_no_currency_leg_for_a_transfer_between_two_sek_accounts_or_with_no_19xx_counter_leg(self, w: World) -> None:
    await given(w, [row(id="ca-1930", iban=OTHER), row(id="ca-savings", ledger_account="1931", iban="SE9998887776665554443332")], {"conn-live": "active"})
    transfer = await guard(w, "1931", "1930", "1930", "ca-1930")
    assert (transfer["refusedLedger"], transfer["currencyLegs"]) == (None, [])
    assert (await guard(w, "5010", "1930", "1930", "ca-1930"))["currencyLegs"] == []

  async def test_refuses_a_revoked_held_twin_of_a_live_row(self, w: World) -> None:
    await given(
      w,
      [
        row(id="ca-live", ledger_account="1940", bank_connection_id="conn-live"),
        row(id="ca-orphan", ledger_account="1931", bank_connection_id="conn-old"),
        row(id="ca-savings", ledger_account="1930", bank_connection_id="conn-live", iban=OTHER),
      ],
      {"conn-live": "active", "conn-old": "revoked"},
    )
    assert (await guard(w, "1931", "1930", "1930", "ca-savings"))["refusedLedger"] == "1931"

  async def test_accepts_a_revoked_held_row_without_a_live_twin_as_counter(self, w: World) -> None:
    # Company shape from prod: 1930 and 1940 (different IBANs) both on one revoked connection; a 1940 -> 1930
    # transfer must still book.
    await given(
      w,
      [
        row(id="ca-1930", ledger_account="1930", bank_connection_id="conn-old"),
        row(id="ca-1940", ledger_account="1940", bank_connection_id="conn-old", iban=OTHER),
      ],
      {"conn-old": "revoked"},
    )
    result = await guard(w, "1930", "1940", "1940", "ca-1940")
    assert result["refusedLedger"] is None
    assert result["mappingResult"]["debit_account"] == "1930"


def topology_fixture() -> list[dict[str, Any]]:
  return [
    row(id="ca-live", ledger_account="1940", bank_connection_id="conn-live", currency="SEK"),
    # Demoted same-IBAN same-currency twin: orphaned, and a twin of ca-live.
    row(id="ca-twin", ledger_account="1931", bank_connection_id=None, currency="SEK"),
    # Same IBAN, other currency: a real pocket, neither orphaned nor a twin.
    row(id="ca-gbp", ledger_account="1937", bank_connection_id=None, currency="GBP"),
    # Revoked-held, no twin: a real disconnected account.
    row(id="ca-old", ledger_account="1930", bank_connection_id="conn-old", iban=OTHER),
  ]


TOPOLOGY_STATUSES = {"conn-live": "active", "conn-old": "revoked"}


@pytest.mark.asyncio
class TestLoadCounterLegTopology:
  async def test_derives_the_settlement_ledger_and_the_same_currency_twins_of_a_row(self, w: World) -> None:
    await given(w, topology_fixture(), TOPOLOGY_STATUSES)
    topology = await load_counter_leg_topology(w.session, w.company_id)
    assert topology is not None
    context = topology.context_for(w.id("ca-live"))
    assert context.settlement_ledger == "1940"
    assert list(context.twins) == ["1931"]

  async def test_gives_an_other_currency_pocket_no_twins_and_null_unknown_ids_no_settlement_ledger(self, w: World) -> None:
    await given(w, topology_fixture(), TOPOLOGY_STATUSES)
    topology = await load_counter_leg_topology(w.session, w.company_id)
    assert topology is not None
    gbp = topology.context_for(w.id("ca-gbp"))
    assert (gbp.settlement_ledger, set(gbp.twins)) == ("1937", set())
    for unknown in (None, w.id("ca-unknown")):
      context = topology.context_for(unknown)
      assert (context.settlement_ledger, set(context.twins)) == (None, set())

  async def test_caches_the_per_row_context_and_never_re_queries(self, w: World) -> None:
    await given(w, topology_fixture(), TOPOLOGY_STATUSES)
    async with statements(w.session) as seen:
      topology = await load_counter_leg_topology(w.session, w.company_id)
      assert topology is not None
      first = topology.context_for(w.id("ca-live"))
      assert topology.context_for(w.id("ca-live")) is first
    reads = [s for s in seen if s.lstrip().upper().startswith("SELECT")]
    assert len([s for s in reads if "FROM cash_accounts" in s]) == 1
    assert len([s for s in reads if "FROM bank_connections" in s]) == 1

  async def test_exposes_the_same_orphan_set_the_commit_guard_refuses_on_the_same_fixture(self, w: World) -> None:
    await given(w, topology_fixture(), TOPOLOGY_STATUSES)
    topology = await load_counter_leg_topology(w.session, w.company_id)
    assert topology is not None
    assert list(topology.orphaned) == ["1931"]
    # guard_counter_legs on the same fixture: the twin is refused as counter, the GBP pocket and the revoked-held 1930
    # are accepted.
    for counter, expected in (("1931", "1931"), ("1937", None), ("1930", None)):
      assert (await guard(w, counter, "1940", "1940", "ca-live"))["refusedLedger"] == expected

  async def test_returns_null_when_the_row_lookup_fails(self, w: World) -> None:
    await given(w, topology_fixture(), TOPOLOGY_STATUSES)
    async with hidden(w.session, "cash_accounts"):
      assert await load_counter_leg_topology(w.session, w.company_id) is None


@pytest.mark.asyncio
class TestOtherCurrencyPocketBesideALivePocket:
  async def pockets(self, w: World) -> None:
    await given(
      w,
      [
        row(id="ca-sek", ledger_account="1935", currency="SEK", bank_connection_id="conn-live"),
        row(id="ca-gbp", ledger_account="1937", currency="GBP", bank_connection_id=None),
      ],
      {"conn-live": "active"},
    )

  async def test_guard_counter_legs_accepts_the_manual_gbp_pocket_as_counter_of_a_sek_to_gbp_conversion(self, w: World) -> None:
    await self.pockets(w)
    result = await guard(w, "1937", "1935", "1935", "ca-sek")
    assert result["refusedLedger"] is None
    assert result["mappingResult"]["debit_account"] == "1937"

  async def test_find_pairable_cash_account_by_iban_still_proposes_the_manual_gbp_pocket(self, w: World) -> None:
    await self.pockets(w)
    assert (await pairable(w, "ca-sek"))["ledger_account"] == "1937"


CLEAN = {"refusedLedger": None, "repointCashAccountId": None}


async def booked(w: World, accounts: list[str], settlement_id: str | None) -> dict[str, Any]:
  result = await guard_booked_counter_lines(w.session, w.company_id, accounts, w.id(settlement_id) if settlement_id else None)
  return {**result, "repointCashAccountId": w.label(result["repointCashAccountId"])}


@pytest.mark.asyncio
class TestGuardBookedCounterLines:
  async def test_refuses_a_19xx_line_that_is_an_active_twin_of_the_transactions_own_row(self, w: World) -> None:
    # The issue's dialog shape: 1930 and 1931 both enabled on one active connection, a learned template pre-fills 1930
    # debit / 1931 credit.
    await given(w, [row(id="ca-1930", ledger_account="1930"), row(id="ca-1931", ledger_account="1931")], {"conn-live": "active"})
    assert (await booked(w, ["1930", "1931"], "ca-1930"))["refusedLedger"] == "1931"

  async def test_refuses_a_19xx_line_on_a_revoked_held_twin_of_the_transactions_own_row(self, w: World) -> None:
    await given(
      w,
      [row(id="ca-live", ledger_account="1940"), row(id="ca-orphan", ledger_account="1931", bank_connection_id="conn-old")],
      {"conn-live": "active", "conn-old": "revoked"},
    )
    assert (await booked(w, ["1931", "1940"], "ca-live"))["refusedLedger"] == "1931"

  async def test_accepts_a_transfer_to_a_revoked_held_account_without_a_live_twin(self, w: World) -> None:
    await given(
      w,
      [row(id="ca-live", ledger_account="1940"), row(id="ca-old", ledger_account="1930", bank_connection_id="conn-old", iban=OTHER)],
      {"conn-live": "active", "conn-old": "revoked"},
    )
    assert await booked(w, ["1930", "1940"], "ca-live") == CLEAN

  async def test_accepts_another_currency_pocket_of_the_same_iban_and_a_real_transfer_to_another_account(self, w: World) -> None:
    await given(
      w,
      [
        row(id="ca-sek", ledger_account="1935", currency="SEK"),
        row(id="ca-gbp", ledger_account="1937", currency="GBP", bank_connection_id=None),
        row(id="ca-savings", ledger_account="1940", iban=OTHER),
      ],
      {"conn-live": "active"},
    )
    assert await booked(w, ["1935", "1937"], "ca-sek") == CLEAN
    # The TS's second fixture is the same company without the GBP pocket.
    await w.session.execute(text("DELETE FROM cash_accounts WHERE id = :id"), {"id": w.id("ca-gbp")})
    assert await booked(w, ["1935", "1940"], "ca-sek") == CLEAN

  async def test_only_reads_the_own_row_for_an_ordinary_booking_whose_single_bank_line_is_the_own_ledger(self, w: World) -> None:
    await given(w, [row(id="ca-1930", ledger_account="1930")], {"conn-live": "active"})
    async with statements(w.session) as seen:
      assert await booked(w, ["6200", "2640", "1930"], "ca-1930") == CLEAN
    reads = [s for s in seen if s.lstrip().upper().startswith("SELECT")]
    cash_reads = [s for s in reads if "cash_accounts" in s]
    assert len(cash_reads) == 1
    assert "ledger_account" in cash_reads[0]
    assert "SELECT *" not in cash_reads[0]
    assert [s for s in reads if "bank_connections" in s] == []

  async def test_does_not_look_anything_up_when_the_transaction_has_no_cash_accounts_row(self, w: World) -> None:
    async with statements(w.session) as seen:
      assert await booked(w, ["6200", "2640", "1930"], None) == CLEAN
    assert [s for s in seen if "cash_accounts" in s] == []

  async def test_re_points_a_stranded_row_when_its_single_bank_line_is_the_live_sibling_ledger(self, w: World) -> None:
    # The #1643 prod shape: the transaction sits on the demoted 1931, the user types the bank leg on the live 1940
    # (where the money is) against a P&L account. The booking posts on 1940 and the row moves there.
    await given(w, [row(id="ca-orphan", ledger_account="1931", bank_connection_id=None), row(id="ca-live", ledger_account="1940")], {"conn-live": "active"})
    assert await booked(w, ["1940", "8311"], "ca-orphan") == {"refusedLedger": None, "repointCashAccountId": "ca-live"}

  async def test_refuses_a_single_bank_line_on_a_dead_twin_instead_of_stranding_the_bank_leg_there(self, w: World) -> None:
    # Live 1940 row, dialog pre-filled the bank leg on the revoked 1931 twin from a template learned before the
    # reconnect: posting it would put the only bank leg on a ledger no connection feeds. Refused, as manualLink
    # refuses the same voucher.
    await given(
      w,
      [row(id="ca-live", ledger_account="1940"), row(id="ca-orphan", ledger_account="1931", bank_connection_id="conn-old")],
      {"conn-live": "active", "conn-old": "revoked"},
    )
    assert await booked(w, ["1931", "8311"], "ca-live") == {"refusedLedger": "1931", "repointCashAccountId": None}

  async def test_refuses_a_single_bank_line_on_a_disabled_twin_even_when_the_own_row_is_released(self, w: World) -> None:
    await given(
      w,
      [
        row(id="ca-released", ledger_account="1931", bank_connection_id=None),
        row(id="ca-disabled", ledger_account="1930", enabled=False, bank_connection_id=None),
      ],
    )
    assert await booked(w, ["1930", "8311"], "ca-released") == {"refusedLedger": "1930", "repointCashAccountId": None}

  async def test_posts_as_typed_when_the_single_bank_line_is_an_unrelated_ledger(self, w: World) -> None:
    await given(w, [row(id="ca-1930", ledger_account="1930"), row(id="ca-savings", ledger_account="1940", iban=OTHER)], {"conn-live": "active"})
    assert await booked(w, ["1940", "8311"], "ca-1930") == CLEAN
