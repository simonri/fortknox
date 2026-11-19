"""Ports of three categorize_matched_transaction suites whose subject is the posted mapping (the queued answers are
database rows: settings, cash accounts with their connections, chart rows, an open 2026 period):

- src/lib/transactions/__tests__/categorize-core.orphaned-counter.test.ts (2): the orphaned counter-account guard.
- src/lib/transactions/__tests__/categorize-core.settlement-fallback.test.ts (2): the single-account currency
  fallback of the settlement account (#1722).
- src/lib/transactions/__tests__/categorize-core.vat-registration.test.ts (2, an it.each): a non-registered company
  books no moms line through the mapping seam.
"""

from datetime import date
from typing import Any

import pytest
import pytest_asyncio
from api.tests.banking.categorize_core_world import Core, core, mute_propagation, set_settings, tx
from api.tests.banking.conftest import insert_bank_connection, insert_cash_account
from api.tests.ledger.conftest import insert_account, insert_period
from api.transactions.categorize_core import categorize_matched_transaction

pytestmark = pytest.mark.asyncio
__all__ = ["core"]


@pytest_asyncio.fixture
async def world(core: Core, monkeypatch: pytest.MonkeyPatch) -> Core:
  mute_propagation(monkeypatch, core)
  await set_settings(core.session, core.company, entity_type="aktiebolag", fiscal_year_start_month=1)
  await insert_period(core.session, core.company, core.user.id)
  return core


async def run(c: Core, opts: Any, **tx_columns: Any) -> dict[str, Any]:
  columns = {"amount": -479, "amount_sek": -479, "exchange_rate": 1, "tx_date": date(2026, 7, 10), **tx_columns}
  tx_id = await tx(c.session, c.company, c.user, **columns)
  return dict(await categorize_matched_transaction(c.session, c.user.id, c.company, tx_id, opts))


# ── orphaned counter-account guard ──────────────────────────────────────────────────────────────────────────────


async def test_refuses_to_book_when_the_override_counter_is_a_revoked_held_twin_of_a_live_row(world: Core) -> None:
  # 1931 exists and is active in the chart (the orphaned ledger was auto-created there by the broken reconnect); the
  # cash_accounts scan finds it held by a revoked connection and sharing its (IBAN, currency) with the live 1940 row.
  await insert_account(world.session, world.company, world.user.id, "1931")
  live = await insert_bank_connection(world.session, world.company, world.user.id, status="active")
  old = await insert_bank_connection(world.session, world.company, world.user.id, status="revoked")
  await insert_cash_account(world.session, world.company, ledger_account="1940", bank_connection_id=live, iban="SE455")
  await insert_cash_account(world.session, world.company, ledger_account="1931", bank_connection_id=old, iban="SE455")

  result = await run(
    world,
    {"category": "income_services", "vatTreatment": "exempt", "accountOverride": "1931"},
    amount="217.04",
    amount_sek="217.04",
    description="Insättningsränta",
  )

  assert result["status"] == 400
  assert "1931" in result["error"]
  assert "frånkopplad" in result["error"]
  assert world.created == []


async def test_still_books_when_the_19xx_counter_is_a_live_cash_account(world: Core) -> None:
  # 1940 is held by an ACTIVE connection: a genuine transfer target, not orphaned. (Its currency keeps it out of the
  # SEK settlement fallback, the TS's queued empty fallback listing: the bank leg stays 1930.)
  await insert_account(world.session, world.company, world.user.id, "1940")
  live = await insert_bank_connection(world.session, world.company, world.user.id, status="active")
  await insert_cash_account(world.session, world.company, ledger_account="1940", bank_connection_id=live, iban="SE455", currency="EUR")

  result = await run(world, {"category": "expense_other", "vatTreatment": "exempt", "accountOverride": "1940"}, amount=-500, amount_sek=-500)

  assert "error" not in result
  assert world.created != []


# ── settlement-account currency fallback (#1722) ─────────────────────────────────────────────────────────────


async def test_books_the_bank_leg_on_the_single_enabled_cash_account_not_the_hardcoded_1930(world: Core) -> None:
  # The company's ONLY enabled SEK cash account books on 1920; a disabled one and a EUR one do not count.
  await insert_cash_account(world.session, world.company, ledger_account="1920")
  await insert_cash_account(world.session, world.company, ledger_account="1940", enabled=False)
  await insert_cash_account(world.session, world.company, ledger_account="1950", currency="EUR")

  result = await run(world, {"category": "expense_office"}, description="KONTORSMATERIAL")

  assert "error" not in result
  assert result["data"]["journal_entry_id"] == world.journal_entry_ids[0]
  # The mapping's 1930 leg was rewritten to the company's real settlement account.
  assert world.created[0]["mapping"]["credit_account"] == "1920"


async def test_keeps_1930_when_the_company_has_several_enabled_accounts_in_the_currency(world: Core) -> None:
  await insert_cash_account(world.session, world.company, ledger_account="1920")
  await insert_cash_account(world.session, world.company, ledger_account="1930")

  result = await run(world, {"category": "expense_office"}, description="KONTORSMATERIAL")

  assert "error" not in result
  assert world.created[0]["mapping"]["credit_account"] == "1930"


# ── VAT registration ─────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("vat_registered", [False, True])
async def test_books_a_company_with_vat_registered_through_the_mapping_seam(world: Core, vat_registered: bool) -> None:
  await set_settings(world.session, world.company, entity_type="ideell_forening", fiscal_year_start_month=1, vat_registered=vat_registered)

  result = await run(world, {"category": "expense_software"}, amount=-1250, amount_sek=-1250, description="ADOBE")

  assert "error" not in result
  assert result["data"]["journal_entry_id"] == world.journal_entry_ids[0]
  mapping = world.created[0]["mapping"]
  assert mapping["debit_account"] == "5420"
  if vat_registered:
    (line,) = mapping["vat_lines"]
    assert line["account_number"] == "2641"
    assert line["debit_amount"] == 250
  else:
    assert mapping["vat_lines"] == []
