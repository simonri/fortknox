"""The cash account operations run their services (src/lib/operations/cash-accounts.ts). Accounted tests them through its doors, whose
test files come with the v1 routes and the MCP tools (public_api.api.01, mcp.api.04); what each operation says of itself and accepts is
pinned to Accounted in tests/parity/agent/test_parity_agent_api07_part1.py."""

from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.common.logger import create_logger
from api.common.zod import parse, zod_output
from api.operations import cash_accounts
from api.operations.types import Operation, OperationContext, OperationOutcome
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

GIRO = {"name": "Sparkonto", "currency": "SEK", "payee": {"bank_name": "SEB", "bankgiro": "5050-1234"}}


class Desk:
  def __init__(self, session: AsyncSession, seeded: Seeded) -> None:
    self.session, self.seeded = session, seeded

  async def run(self, operation: Operation, body: dict[str, Any], *, dry_run: bool = False) -> OperationOutcome:
    """As a door runs it: the input parsed, then the operation."""
    ctx = OperationContext(session=self.session, company_id=self.seeded.company_id, user_id=self.seeded.user_id, log=create_logger("test"))
    return await operation.run(ctx, zod_output(parse(operation.input, body)), dry_run=dry_run)

  async def answer(self, operation: Operation, body: dict[str, Any]) -> Any:
    """What a write answers, held to the operation's output."""
    outcome = await self.run(operation, body)
    assert outcome.ok, outcome
    parse(operation.output, outcome.data)
    return outcome.data

  async def create(self, **fields: Any) -> Any:
    return await self.answer(cash_accounts.CASH_ACCOUNTS_CREATE, {**GIRO, **fields})

  async def stored(self) -> dict[str, Any]:
    rows = await self.session.execute(
      text("SELECT id::text, name, is_primary, enabled, voucher_series, bankgiro FROM cash_accounts WHERE company_id = :c"), {"c": self.seeded.company_id}
    )
    return {row.id: row for row in rows}

  async def as_member(self) -> None:
    await self.session.execute(text("UPDATE company_members SET role = 'member' WHERE company_id = :c"), {"c": self.seeded.company_id})


@pytest_asyncio.fixture
async def desk(session: AsyncSession) -> Desk:
  return Desk(session, await seed_company(session))


async def test_create_answers_the_curated_account_without_a_balance_and_a_dry_run_writes_nothing(desk: Desk) -> None:
  before = await desk.stored()
  preview = await desk.run(cash_accounts.CASH_ACCOUNTS_CREATE, GIRO, dry_run=True)
  assert (preview.ok, preview.dry_run, preview.preview["ledger_auto_picked"]) == (True, True, True)
  assert await desk.stored() == before

  outcome = await desk.run(cash_accounts.CASH_ACCOUNTS_CREATE, GIRO)
  assert (outcome.ok, outcome.created) == (True, True)
  parse(cash_accounts.CashAccountOutput, outcome.data)
  assert set(outcome.data) == set(cash_accounts.CashAccountOutput.model_fields)
  answered = {key: outcome.data[key] for key in ("kind", "ledger_account", "source", "bank_connected", "enabled", "is_primary", "invoice_payee")}
  assert answered == {
    "kind": "bank",
    "ledger_account": preview.preview["ledger_account"],
    "source": "manual",
    "bank_connected": False,
    "enabled": True,
    "is_primary": False,
    "invoice_payee": True,
  }
  assert (outcome.data["payee"]["bank_name"], outcome.data["payee"]["bankgiro"], outcome.data["payee"]["iban"]) == ("SEB", "5050-1234", None)
  assert outcome.data["cash_account_id"] in await desk.stored()


async def test_the_printed_iban_is_the_payees_and_the_accounts_own_is_its_bank_identity(desk: Desk) -> None:
  account = await desk.create(payee={"iban": "SE45 5000 0000 0583 9825 7466"})
  await desk.session.execute(text("UPDATE cash_accounts SET payee_iban = 'DE89370400440532013000' WHERE id = :id"), {"id": account["cash_account_id"]})
  account = await desk.answer(cash_accounts.CASH_ACCOUNTS_UPDATE, {"cash_account_id": account["cash_account_id"], "voucher_series": "K"})
  assert (account["iban"], account["payee"]["iban"]) == ("SE4550000000058398257466", "DE89370400440532013000")


async def test_create_makes_a_company_card_on_a_liability_account(desk: Desk) -> None:
  card = await desk.answer(
    cash_accounts.CASH_ACCOUNTS_CREATE,
    {"kind": "card", "name": "Eurocard", "currency": "SEK", "card_issuer": "eurocard", "ledger_account": "2890", "card_last4": ["1234"]},
  )
  assert (card["kind"], card["ledger_account"], card["card_issuer"], card["card_last4"], card["invoice_payee"]) == ("card", "2890", "eurocard", ["1234"], False)


async def test_update_changes_only_what_was_sent(desk: Desk) -> None:
  account = await desk.create()
  ref = {"cash_account_id": account["cash_account_id"]}
  preview = await desk.run(cash_accounts.CASH_ACCOUNTS_UPDATE, {**ref, "voucher_series": "K"}, dry_run=True)
  assert (preview.dry_run, preview.preview) == (True, {**ref, "changes": {"voucher_series": "K"}})
  assert (await desk.stored())[account["cash_account_id"]].voucher_series is None
  changed = await desk.answer(cash_accounts.CASH_ACCOUNTS_UPDATE, {**ref, "voucher_series": "K"})
  assert changed == {**account, "voucher_series": "K"}
  assert (await desk.run(cash_accounts.CASH_ACCOUNTS_UPDATE, {"cash_account_id": str(uuid4()), "voucher_series": "K"})).code == "CASH_ACCOUNT_NOT_FOUND"


async def test_set_primary_moves_the_flag(desk: Desk) -> None:
  account = await desk.create()
  ref = {"cash_account_id": account["cash_account_id"]}
  assert (await desk.run(cash_accounts.CASH_ACCOUNTS_SET_PRIMARY, ref, dry_run=True)).preview["already_primary"] is False
  assert (await desk.answer(cash_accounts.CASH_ACCOUNTS_SET_PRIMARY, ref))["is_primary"] is True
  assert [row_id for row_id, row in (await desk.stored()).items() if row.is_primary] == [account["cash_account_id"]]


async def test_set_payee_default_answers_every_default(desk: Desk) -> None:
  account = await desk.create()
  body = {"currency": "SEK", "cash_account_id": account["cash_account_id"]}
  assert (await desk.run(cash_accounts.CASH_ACCOUNTS_SET_PAYEE_DEFAULT, body, dry_run=True)).preview["action"] == "set"
  assert await desk.answer(cash_accounts.CASH_ACCOUNTS_SET_PAYEE_DEFAULT, body) == {"defaults": [body]}
  assert (await desk.run(cash_accounts.CASH_ACCOUNTS_SET_PAYEE_DEFAULT, {**body, "currency": "EUR"})).code == "INVOICE_PAYEE_ACCOUNT_INVALID"
  assert await desk.answer(cash_accounts.CASH_ACCOUNTS_SET_PAYEE_DEFAULT, {**body, "cash_account_id": None}) == {"defaults": []}


async def test_change_ledgers_answers_the_moves_without_the_banks_own_ids(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
  move = {
    "cash_account_id": str(uuid4()),
    "name": "Valutakonto",
    "iban_last4": None,
    "currency": "USD",
    "from_ledger": "1930",
    "to_ledger": "1933",
    "booked_rows": 4,
    "unbooked_rows": 20,
    "swapped": False,
  }
  view = {"connection_id": str(uuid4()), "moves": [{"uid": "bank-1", **move}]}
  seen: list[Any] = []

  async def service(_ctx: Any, accounts: Any, *, dry_run: bool) -> OperationOutcome:
    seen.append((accounts, dry_run))
    return OperationOutcome(ok=True, dry_run=True, preview=view) if dry_run else OperationOutcome(ok=True, data=view)

  body = {"accounts": [{"cash_account_id": move["cash_account_id"], "ledger_account": "1933"}]}
  monkeypatch.setattr(cash_accounts, "change_cash_account_ledgers", service)
  assert (await desk.run(cash_accounts.CASH_ACCOUNTS_CHANGE_LEDGERS, body, dry_run=True)).preview == view
  assert await desk.answer(cash_accounts.CASH_ACCOUNTS_CHANGE_LEDGERS, body) == {**view, "moves": [move]}
  assert seen == [(body["accounts"], True), (body["accounts"], False)]


async def test_change_ledgers_refuses_an_account_no_bank_syncs(desk: Desk) -> None:
  account = await desk.create()
  body = {"accounts": [{"cash_account_id": account["cash_account_id"], "ledger_account": "1940"}]}
  refused = await desk.run(cash_accounts.CASH_ACCOUNTS_CHANGE_LEDGERS, body)
  assert (refused.ok, refused.code, refused.details["reason"]) == (False, "VALIDATION_ERROR", "not_bank_connected")


@pytest.mark.parametrize("dry_run", [True, False])
async def test_only_an_owner_or_admin_may_but_the_voucher_series_is_any_writers(desk: Desk, dry_run: bool) -> None:
  ref = {"cash_account_id": (await desk.create())["cash_account_id"]}
  await desk.as_member()
  for operation, body in (
    (cash_accounts.CASH_ACCOUNTS_CREATE, {**GIRO, "name": "Ett till"}),
    (cash_accounts.CASH_ACCOUNTS_UPDATE, {**ref, "bankgiro": "5050-9999"}),
    (cash_accounts.CASH_ACCOUNTS_SET_PRIMARY, ref),
    (cash_accounts.CASH_ACCOUNTS_SET_PAYEE_DEFAULT, {**ref, "currency": "SEK"}),
    (cash_accounts.CASH_ACCOUNTS_CHANGE_LEDGERS, {"accounts": [{**ref, "ledger_account": "1940"}]}),
  ):
    assert (await desk.run(operation, body, dry_run=dry_run)).code == "FORBIDDEN", operation.id
  assert (await desk.run(cash_accounts.CASH_ACCOUNTS_UPDATE, {**ref, "voucher_series": "K"}, dry_run=dry_run)).ok
