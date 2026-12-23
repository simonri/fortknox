"""Port of src/lib/transactions/__tests__/categorize-core.override.test.ts (11): categorize_matched_transaction's
accountOverride commit path, the atomic unignore and the guarded (CAS) update.

The account can be deactivated between MCP staging and approval, so the core re-applies and re-validates the
override. The chart rows, settings and an open 2026 period are database rows; the real category mapping and
apply_account_override run. A concurrent categorization is a second request linking the row while the faked engine
posts ours; the refused link is a BEFORE trigger raising the check-constraint error. Three cases wait for
banking.delta.17 and name the seams they assume there: categorize_core.snapshot_suggestions and record_decisions (the
suggestion log, agent's), and opts["loadChart"], a chart loader the bulk driver shares.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.tests.banking.categorize_core_world import Core, behind_categorize_core, core, mute_propagation, set_settings, tx
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import fetch_row, refuse, replica
from api.tests.ledger.conftest import insert_account, insert_period
from api.transactions.categorize_core import categorize_matched_transaction
from sqlalchemy import text

pytestmark = pytest.mark.asyncio
__all__ = ["core"]


@pytest_asyncio.fixture
async def world(core: Core, monkeypatch: pytest.MonkeyPatch) -> Core:
  mute_propagation(monkeypatch, core)
  await set_settings(core.session, core.company, entity_type="aktiebolag", fiscal_year_start_month=1)
  await insert_period(core.session, core.company, core.user.id)
  return core


async def row(c: Core, **columns: Any) -> str:
  values = {"amount": -479, "amount_sek": -479, "exchange_rate": 1, "tx_date": date(2026, 7, 10), "description": "SECOND HAND BUTIK", **columns}
  return await tx(c.session, c.company, c.user, **values)


async def run(c: Core, tx_id: str, opts: Any) -> dict[str, Any]:
  return dict(await categorize_matched_transaction(c.session, c.user.id, c.company, tx_id, opts))


async def test_atomically_unignores_the_transaction_when_categorizing_it(world: Core) -> None:
  tx_id = await row(world, is_ignored=True)

  result = await run(world, tx_id, {"category": "private"})

  assert "error" not in result
  stored = await fetch_row(world.session, "transactions", UUID(tx_id))
  assert (stored["is_business"], stored["category"], stored["is_ignored"], str(stored["journal_entry_id"])) == (
    False,
    "private",
    False,
    world.journal_entry_ids[0],
  )
  (evt,) = world.emitted
  assert evt.payload.transaction["is_ignored"] is False


async def test_returns_a_race_conflict_and_stornos_the_orphan_when_the_guarded_update_matches_no_row(world: Core, monkeypatch: pytest.MonkeyPatch) -> None:
  tx_id = await row(world)
  await race(world, monkeypatch, tx_id)

  result = await run(world, tx_id, {"category": "private"})

  assert result["status"] == 409
  ((company_id, user_id, je, explanation),) = world.reversed
  assert (str(company_id), str(user_id), je) == (str(world.company), str(world.user.id), world.journal_entry_ids[0])
  assert isinstance(explanation, str)


async def test_posts_the_entry_with_the_override_on_the_business_side(world: Core) -> None:
  await insert_account(world.session, world.company, world.user.id, "4020")
  tx_id = await row(world)

  result = await run(world, tx_id, {"category": "expense_other", "vatTreatment": "exempt", "accountOverride": "4020"})

  assert "error" not in result
  assert result["data"]["journal_entry_id"] == world.journal_entry_ids[0]
  mapping = world.created[0]["mapping"]
  assert (mapping["debit_account"], mapping["credit_account"]) == ("4020", "1930")


@behind_categorize_core("the booking is recorded in the suggestion log with its proposal")
async def test_records_the_decision_with_the_proposal_the_agent_booked_from(world: Core, monkeypatch: pytest.MonkeyPatch) -> None:
  from api.transactions import categorize_core as core_module

  recorded: list[tuple[Any, ...]] = []

  async def snapshot(_session: Any, company_id: Any, _tx_ids: Any) -> dict[str, Any]:
    return {"companyId": str(company_id), "byTransaction": {}}

  async def record(*args: Any) -> None:
    recorded.append(args[1:])

  monkeypatch.setattr(core_module, "snapshot_suggestions", snapshot)
  monkeypatch.setattr(core_module, "record_decisions", record)
  await insert_account(world.session, world.company, world.user.id, "4020")
  tx_id = await row(world)

  await run(world, tx_id, {"category": "expense_other", "vatTreatment": "exempt", "accountOverride": "4020", "proposalId": "assistant:x"})

  ((snapshot_, (decision,), user_id),) = recorded
  assert snapshot_["companyId"] == str(world.company)
  assert str(user_id) == str(world.user.id)
  assert (decision["transactionId"], decision["actedOn"]) == (tx_id, "assistant:x")
  final = decision["final"]
  assert (final["journal_entry_id"], final["account"]) == (world.journal_entry_ids[0], "4020")
  assert final["booking"] == {"kind": "account", "account": "4020", "vat_treatment": "exempt", "category": "expense_other"}
  # The approval door runs no invoice-match intercept, so none is recorded.
  assert decision["checks"] == [
    {"id": check, "result": "pass", "detail": None} for check in ("already_booked", "duplicate", "counter_legs", "chart", "period_lock")
  ]


async def test_books_gross_with_no_auto_vat_line_when_the_override_has_no_explicit_vat_intent(world: Core) -> None:
  await insert_account(world.session, world.company, world.user.id, "4020")
  tx_id = await row(world)

  result = await run(world, tx_id, {"category": "expense_other", "accountOverride": "4020"})

  assert "error" not in result
  mapping = world.created[0]["mapping"]
  assert mapping["debit_account"] == "4020"
  assert mapping["vat_lines"] == []


async def test_posts_the_reverse_charge_basis_on_the_approved_kind_and_none_on_a_basis_account_override(world: Core) -> None:
  await insert_account(world.session, world.company, world.user.id, "4531")

  async def post(account_override: str | None = None) -> list[str]:
    world.created.clear()
    tx_id = await row(world, amount=-250, amount_sek=-250)
    opts: dict[str, Any] = {"category": "expense_software", "vatTreatment": "reverse_charge", "reverseChargeKind": "non_eu_services"}
    if account_override:
      opts["accountOverride"] = account_override
    result = await run(world, tx_id, opts)
    assert "error" not in result
    return [line["account_number"] for line in world.created[0]["mapping"]["vat_lines"]]

  assert await post() == ["2645", "2614", "4531", "4598"]
  assert await post("4531") == ["2645", "2614"]


@behind_categorize_core("reconcileRcBasisWithChart reads the company's momskoder")
async def test_posts_no_reverse_charge_basis_on_a_cost_account_whose_momskod_reports_the_ruta_itself(world: Core) -> None:
  """crm#1096: the second half of the TS's reverse-charge basis case."""
  await insert_account(world.session, world.company, world.user.id, "5420", default_vat_treatment="reverse_charge_non_eu_services")
  await insert_account(world.session, world.company, world.user.id, "4056", default_vat_treatment="reverse_charge_eu_goods")
  opts: dict[str, Any] = {"category": "expense_software", "vatTreatment": "reverse_charge", "reverseChargeKind": "non_eu_services"}

  async def post(**extra: Any) -> list[str]:
    world.created.clear()
    result = await run(world, await row(world, amount=-250, amount_sek=-250), {**opts, **extra})
    assert "error" not in result
    return [line["account_number"] for line in world.created[0]["mapping"]["vat_lines"]]

  assert await post() == ["2645", "2614"]
  assert await post(accountOverride="4056") == ["2645", "2614"]


@behind_categorize_core("the bulk driver shares one chart loader")
async def test_reads_the_momskoder_through_a_loader_the_caller_shares_not_once_per_booking(world: Core) -> None:
  loads: list[None] = []

  async def load_chart() -> dict[str, dict[str, Any]]:
    loads.append(None)
    return {"5420": {"default_vat_treatment": "reverse_charge_eu_services", "default_vat_rate": None}}

  tx_id = await row(world, amount=-250, amount_sek=-250)
  result = await run(world, tx_id, {"category": "expense_software", "vatTreatment": "reverse_charge", "loadChart": load_chart})

  assert "error" not in result
  assert len(loads) == 1
  assert [line["account_number"] for line in world.created[0]["mapping"]["vat_lines"]] == ["2645", "2614"]


async def test_returns_400_never_posts_when_the_override_was_deactivated_after_staging(world: Core) -> None:
  await insert_account(world.session, world.company, world.user.id, "4020", is_active=False)
  tx_id = await row(world)

  result = await run(world, tx_id, {"category": "expense_other", "vatTreatment": "exempt", "accountOverride": "4020"})

  assert result["status"] == 400
  assert "inaktivt" in result["error"]
  assert world.created == []


async def test_returns_400_when_account_override_is_combined_with_category_private(world: Core) -> None:
  tx_id = await row(world)

  result = await run(world, tx_id, {"category": "private", "accountOverride": "4020"})

  assert result["status"] == 400
  assert "private" in result["error"]
  assert world.created == []


async def test_stornos_a_posted_entry_when_the_ignored_row_constraint_rejects_the_link(world: Core) -> None:
  tx_id = await row(world, is_ignored=True)
  message = 'new row for relation "transactions" violates check constraint "transactions_is_ignored_no_journal_entry"'

  async with refuse(world.session, "transactions", "UPDATE", message, "23514"):
    result = await run(world, tx_id, {"category": "private"})

  assert result["status"] == 409
  ((company_id, user_id, je, explanation),) = world.reversed
  assert (str(company_id), str(user_id), je) == (str(world.company), str(world.user.id), world.journal_entry_ids[0])
  assert isinstance(explanation, str)


async def test_uses_a_company_scoped_cas_and_stornos_a_concurrent_loser(world: Core, monkeypatch: pytest.MonkeyPatch) -> None:
  tx_id = await row(world)
  winner = await race(world, monkeypatch, tx_id)

  result = await run(world, tx_id, {"category": "private"})

  assert result["status"] == 409
  assert len(world.reversed) == 1
  # The guarded update matched on id, company and the NULL pointer observed: the winner's link stands.
  stored = await fetch_row(world.session, "transactions", UUID(tx_id))
  assert stored["journal_entry_id"] == winner


async def race(c: Core, monkeypatch: pytest.MonkeyPatch, tx_id: str) -> UUID:
  """A concurrent categorization: after our read, another request links the row to its own posted verifikat."""
  from api.transactions import categorize_core as core_module

  winner = await posted_entry(c.session, c.company, c.user, [("2013", 479, 0), ("1930", 0, 479)])
  faked_create = core_module.create_transaction_journal_entry

  async def create_then_lose(*args: Any) -> Any:
    entry = await faked_create(*args)
    async with replica(c.session):
      await c.session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :id"), {"je": winner, "id": UUID(tx_id)})
    return entry

  monkeypatch.setattr(core_module, "create_transaction_journal_entry", create_then_lose)
  return winner
