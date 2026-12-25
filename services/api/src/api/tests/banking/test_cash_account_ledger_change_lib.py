"""Port of src/lib/cash-accounts/__tests__/ledger-change.test.ts (27 cases, 35 rows) and ledger-change.busy-retry.test.ts
(4): change which 19xx ledger account a connected bank account books on (api.cash_accounts.ledger_change).

The TS queued every read and mocked the save; here the connection, cash accounts, bank rows, payee details, membership and
the save are real rows and the real save_bank_account_selection (its calls recorded), so a case also checks where the
account ended up. A refused save is a raised refusal: the busy one by the database itself, in the save's own statement. The
bank rows' twins (LEDGER_MOVE_TWINS) and the event bus are stand-ins, as in the TS. "never compares with an account that has
a bank identity or is this connection's own" is two worlds: the TS put two rows on 1930, which UNIQUE (company_id,
ledger_account) refuses.
"""

import json
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.agent import service as agent_service
from api.bookkeeping.cash_account_busy import CASH_ACCOUNT_BUSY_RETRY
from api.cash_accounts import configuration, ledger_change
from api.cash_accounts.ledger_change import change_bank_account_ledgers, change_cash_account_ledgers
from api.cash_accounts.manage import CashAccountOperationContext, CashAccountRpcError
from api.cash_accounts.move_twins import LedgerMoveTwins
from api.common.structured_errors import get_error_entry
from api.invoices.service import OperationOutcome
from api.models.user import User
from api.sie import service as sie_service
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.banking.cash_world import hidden
from api.tests.banking.conftest import insert_cash_account, insert_transaction, set_role
from api.tests.banking.match_fakes import insert_invoice
from api.tests.banking.test_enable_banking_callback_e2e import build_sie_account_rows
from api.tests.banking.test_enable_banking_trigger_sync import Bus
from api.tests.fixtures.pg import Line, Seeded, insert_fiscal_period, insert_posted_journal_entry
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.ledger.test_riksbanken import RecordingLog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

OTHER_IBAN = "SE4550000000058398257466"
PAYEE = ("invoice-configuration", "invoice-default")


def account(uid: str, **overrides: Any) -> dict[str, Any]:
  return {"uid": uid, "name": f"Konto {uid}", "iban": f"SE000000000000000000{uid}", "currency": "SEK", "enabled": True, **overrides}


def ask(uid: str, ledger: str) -> list[dict[str, str]]:
  return [{"uid": uid, "ledger_account": ledger}]


def no_plan() -> dict[str, Any]:
  return {"set_aside": [], "over_booked_buckets": 0}


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session = session
    self.company = company
    self.user_id = user.id
    self.log = RecordingLog()
    self.ctx = CashAccountOperationContext(session=session, company_id=company, user_id=user.id, log=self.log)  # type: ignore[arg-type]
    self.connection = ""
    self.ids: dict[str, str] = {}
    self.saves: list[dict[str, Any]] = []
    self.save_errors: list[Exception] = []
    self.bus = Bus()
    self.prepare = AsyncSpy(no_plan())
    self.apply = AsyncSpy(0)
    self.admin_checks = 0

    real_save = configuration.save_bank_account_selection
    real_admin = agent_service.require_company_admin

    async def save(session: Any, company_id: Any, user_id: Any, connection_id: Any, token: str, selections: Any) -> Any:
      self.saves.append({"connection_id": connection_id, "token": token, "selections": selections})
      if self.save_errors:
        raise self.save_errors.pop(0)
      return await real_save(session, company_id, user_id, connection_id, token, selections)

    async def require_company_admin(*args: Any) -> Any:
      self.admin_checks += 1
      return await real_admin(*args)

    monkeypatch.setattr(configuration, "save_bank_account_selection", save)
    monkeypatch.setattr(agent_service, "require_company_admin", require_company_admin)
    monkeypatch.setattr(ledger_change, "event_bus", self.bus)
    monkeypatch.setattr(ledger_change, "LEDGER_MOVE_TWINS", LedgerMoveTwins(module="transactions", prepare=self.prepare, apply=self.apply))
    fake_if_stubbed(monkeypatch, sie_service, "build_sie_account_rows", build_sie_account_rows)

  async def connect(self, accounts: list[dict[str, Any]], *, status: str = "active", aggregator: str = "open_payments", bank_name: str = "Testbanken") -> str:
    id_ = str(uuid4())
    await self.session.execute(
      text("""INSERT INTO bank_connections (id, company_id, user_id, bank_name, status, aggregator, bic, session_id, accounts_data)
              VALUES (:id, :c, :u, :b, :s, :a, :bic, :sid, CAST(:data AS jsonb))"""),
      {
        "id": id_,
        "c": self.company,
        "u": self.user_id,
        "b": bank_name,
        "s": status,
        "a": aggregator,
        "bic": "ESSESESS" if aggregator == "open_payments" else None,
        "sid": f"session-{id_}" if status != "revoked" else None,
        "data": json.dumps(accounts),
      },
    )
    return id_

  async def cash(self, label: str, uid: str | None, ledger: str, **overrides: Any) -> str:
    """The TS's cashRow(): a synced row of the connection when `uid` is given, else a manual one without an IBAN."""
    columns = {
      "bank_connection_id": self.connection if uid else None,
      "external_uid": uid,
      "iban": f"SE000000000000000000{uid}" if uid else None,
      "source": "enable_banking" if uid else "manual",
      **overrides,
    }
    self.ids[label] = str(await insert_cash_account(self.session, self.company, ledger_account=ledger, **columns))
    return self.ids[label]

  async def seed(self, accounts: list[dict[str, Any]], cash: list[tuple[Any, ...]], **connection: Any) -> None:
    """`cash` rows are `(label, uid, ledger)` or `(label, uid, ledger, overrides)`."""
    self.connection = await self.connect(accounts, **connection)
    for label, uid, ledger, *rest in cash:
      await self.cash(label, uid, ledger, **(rest[0] if rest else {}))

  async def depends(self, label: str, *dependencies: str) -> None:
    """What cash_account_retirement_dependencies answers for the row, as rows."""
    id_ = self.ids[label]
    for dependency in dependencies:
      if dependency == "invoice-configuration":
        await self.session.execute(text("UPDATE cash_accounts SET bankgiro = '123-4567' WHERE id = :id"), {"id": id_})
      elif dependency == "invoice-default":
        await self.session.execute(
          text("INSERT INTO invoice_payee_defaults(company_id, currency, cash_account_id) VALUES (:c, 'SEK', :id)"), {"c": self.company, "id": id_}
        )
      elif dependency == "reconciliation":
        await self.session.execute(
          text("INSERT INTO account_reconciliations(company_id, account_key, through_date, signed_by) VALUES (:c, :k, '2026-01-02', :u)"),
          {"c": self.company, "k": f"bank:{id_}", "u": self.user_id},
        )
      else:
        assert dependency == "invoice-reference"
        await insert_invoice(self.session, self.company, self.user_id, payment_cash_account_id=UUID(id_))

  async def bank_rows(self, label: str, *, booked: int, unbooked: int) -> None:
    ledger = await self.ledger(label)
    for n in range(booked):
      if n == 0:
        period = await insert_fiscal_period(self.session, self.user_id, self.company)
        seeded = Seeded(user_id=self.user_id, company_id=self.company, fiscal_period_id=period)
      entry = await insert_posted_journal_entry(
        self.session, seeded, voucher_number=n + 1, lines=(Line("6110", debit_amount=100), Line(ledger, credit_amount=100))
      )
      await insert_transaction(self.session, self.company, self.user_id, cash_account_id=UUID(self.ids[label]), journal_entry_id=entry)
    for _ in range(unbooked):
      await insert_transaction(self.session, self.company, self.user_id, cash_account_id=UUID(self.ids[label]))

  async def ledger(self, label: str) -> str | None:
    return (await self.session.execute(text("SELECT ledger_account FROM cash_accounts WHERE id = :id"), {"id": self.ids[label]})).scalar_one_or_none()

  async def change(self, accounts: list[dict[str, str]], *, dry_run: bool = False) -> OperationOutcome:
    return await change_bank_account_ledgers(self.ctx, self.connection, accounts, dry_run=dry_run)

  @property
  def selections(self) -> Any:
    return self.saves[-1]["selections"] if self.saves else None

  async def as_member(self) -> None:
    await set_role(self.session, self.company, self.user_id, "member")


@pytest_asyncio.fixture
async def w(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  await session.execute(text("DELETE FROM cash_accounts WHERE company_id = :c"), {"c": company})
  return World(session, company, user, monkeypatch)


def selection(uid: str, ledger: str, reuse: str | None = None) -> dict[str, Any]:
  return {"uid": uid, "enabled": True, "currency": "SEK", "ledger_account": ledger, "reuse_cash_account_id": reuse}


class TestChangeBankAccountLedgers:
  # crm#1395 / PH 211: the plusgiro account was mapped onto 1931 at the first connect, and an Open Payments connection
  # offered no way to change it.
  async def test_previews_a_move_with_the_rows_that_follow_and_the_verifikat_that_stay_writing_nothing(self, w: World) -> None:
    await w.seed([account("1111"), account("2222")], [("cash-a", "1111", "1930"), ("cash-b", "2222", "1931")])
    await w.bank_rows("cash-b", booked=3, unbooked=41)

    outcome = await w.change(ask("2222", "1920"), dry_run=True)

    assert outcome == OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "connection_id": w.connection,
        "moves": [
          {
            "uid": "2222",
            "name": "Konto 2222",
            "iban_last4": "2222",
            "currency": "SEK",
            "cash_account_id": w.ids["cash-b"],
            "from_ledger": "1931",
            "to_ledger": "1920",
            "booked_rows": 3,
            "unbooked_rows": 41,
            "swapped": False,
          }
        ],
      },
    )
    assert w.saves == []
    assert w.bus.events == []
    assert await w.ledger("cash-b") == "1931"

  async def test_saves_the_whole_selection_the_asked_account_moves_in_place_every_other_account_stays_as_it_is(self, w: World) -> None:
    await w.seed(
      [account("1111"), account("2222"), account("3333", enabled=False, ledger_account="1935")],
      [("cash-a", "1111", "1930"), ("cash-b", "2222", "1931")],
    )
    token = (await configuration.read_bank_configuration(w.session, w.company, w.connection))["token"]

    outcome = await w.change(ask("2222", "1920"))

    assert outcome.ok and not outcome.dry_run
    assert [(m["uid"], m["from_ledger"], m["to_ledger"]) for m in outcome.data["moves"]] == [("2222", "1931", "1920")]
    assert w.saves == [
      {
        "connection_id": w.connection,
        "token": token,
        "selections": [
          # Unchanged, and kept on its own row.
          selection("1111", "1930", w.ids["cash-a"]),
          # Moves: no row to reuse, so the save re-ledgers its own row in place.
          selection("2222", "1920"),
          # Not synced: stays off and keeps its soft claim.
          {"uid": "3333", "enabled": False, "currency": "SEK", "ledger_account": "1935", "reuse_cash_account_id": None},
        ],
      }
    ]
    assert (await w.ledger("cash-a"), await w.ledger("cash-b")) == ("1930", "1920")
    [emitted] = w.bus.of("bank_connection.account_selection_changed")
    # The behandlingshistorik of the change: which account, from where, to where.
    assert {k: emitted[k] for k in ("connectionId", "previousStatus", "newStatus", "enabledCount", "totalCount", "ledgerChanges")} == {
      "connectionId": w.connection,
      "previousStatus": "active",
      "newStatus": "active",
      "enabledCount": 2,
      "totalCount": 3,
      "ledgerChanges": [{"cashAccountId": w.ids["cash-b"], "uid": "2222", "from": "1931", "to": "1920"}],
    }

  async def test_is_provider_neutral_an_enable_banking_connection_changes_the_same_way(self, w: World) -> None:
    await w.seed([account("1111")], [("cash-a", "1111", "1930")], aggregator="enable_banking")
    assert (await w.change(ask("1111", "1940"))).ok
    assert w.selections == [selection("1111", "1940")]
    assert await w.ledger("cash-a") == "1940"

  async def test_trades_places_with_a_synced_account_of_the_same_connection_that_sits_on_the_wanted_ledger_account(self, w: World) -> None:
    await w.seed([account("1111"), account("2222")], [("cash-a", "1111", "1930"), ("cash-b", "2222", "1931")])
    outcome = await w.change(ask("2222", "1930"))
    assert [(m["uid"], m["from_ledger"], m["to_ledger"], m["swapped"]) for m in outcome.data["moves"]] == [
      ("1111", "1930", "1931", True),
      ("2222", "1931", "1930", False),
    ]
    assert w.selections == [selection("1111", "1931"), selection("2222", "1930")]
    assert (await w.ledger("cash-a"), await w.ledger("cash-b")) == ("1931", "1930")

  async def test_lets_an_account_that_is_not_synced_yield_the_wanted_ledger_account(self, w: World) -> None:
    await w.seed([account("1111"), account("2222", enabled=False, ledger_account="1940")], [("cash-a", "1111", "1930")])
    assert (await w.change(ask("1111", "1940"))).ok
    assert w.selections == [selection("1111", "1940"), {"uid": "2222", "enabled": False, "currency": "SEK", "reuse_cash_account_id": None}]

  async def test_keeps_the_row_of_the_same_physical_account_already_on_the_wanted_ledger_account(self, w: World) -> None:
    await w.seed([account("1111")], [("cash-a", "1111", "1931"), ("manual-1920", None, "1920", {"iban": "SE0000000000000000001111"})])
    assert (await w.change(ask("1111", "1920"))).ok
    assert w.selections == [selection("1111", "1920", w.ids["manual-1920"])]

  async def test_saves_nothing_when_the_account_already_books_on_that_ledger_account(self, w: World) -> None:
    await w.seed([account("1111")], [("cash-a", "1111", "1930")])
    assert await w.change(ask("1111", "1930")) == OperationOutcome(ok=True, data={"connection_id": w.connection, "moves": []})
    assert w.saves == []

  @pytest.mark.parametrize("status", ["pending_selection", "expired", "error"])
  async def test_refuses_a_connection_with_nothing_to_change_until_it_is_chosen_or_renewed(self, w: World, status: str) -> None:
    await w.seed([account("1111")], [("cash-a", "1111", "1930")], status=status)
    outcome = await w.change(ask("1111", "1940"))
    assert (outcome.ok, outcome.code) == (False, "BANK_LEDGER_CHANGE_NOT_ACTIVE")
    assert w.saves == []

  async def test_refuses_an_account_that_is_not_synced_or_not_in_the_connection(self, w: World) -> None:
    await w.seed([account("1111"), account("2222", enabled=False)], [("cash-a", "1111", "1930")])
    not_synced = await w.change(ask("2222", "1940"))
    assert (not_synced.ok, not_synced.code, not_synced.details) == (False, "VALIDATION_ERROR", {"field": "accounts", "reason": "not_synced", "uid": "2222"})
    unknown = await w.change(ask("9999", "1940"))
    assert (unknown.ok, unknown.code, unknown.details["reason"]) == (False, "VALIDATION_ERROR", "unknown_account")
    assert w.saves == []

  async def test_refuses_two_accounts_on_one_ledger_account_and_one_outside_19xx_before_reading_anything(
    self, w: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await w.seed([account("1111"), account("2222")], [])
    read = AsyncSpy()
    monkeypatch.setattr(configuration, "read_bank_configuration", read)
    conflict = await w.change([*ask("1111", "1940"), *ask("2222", "1940")])
    assert (conflict.ok, conflict.code) == (False, "BANK_SELECTION_LEDGER_CONFLICT")
    outside = await w.change(ask("1111", "3001"))
    assert (outside.ok, outside.code, outside.details["field"]) == (False, "VALIDATION_ERROR", "ledger_account")
    assert read.calls == []

  async def test_answers_404_for_a_connection_the_company_does_not_have(self, w: World) -> None:
    w.connection = str(uuid4())
    outcome = await w.change(ask("1111", "1940"))
    assert (outcome.ok, outcome.code) == (False, "NOT_FOUND")

  async def test_passes_the_database_refusal_on_with_the_sentence_naming_the_bank_account_that_holds_the_ledger_account(self, w: World) -> None:
    await w.seed([account("1111")], [("cash-a", "1111", "1930")])
    other = await w.connect([account("9876")], bank_name="Annanbanken")
    # Synced by another live connection, which gives no IBAN: claimed, not another physical account's.
    await w.cash("other", "9876", "1940", bank_connection_id=other, name="Sparkonto", iban=None)

    outcome = await w.change(ask("1111", "1940"))

    assert (outcome.ok, outcome.code) == (False, "CASH_ACCOUNT_LEDGER_CLAIMED")
    assert "Sparkonto" in str(outcome.error)
    assert w.bus.events == []
    assert await w.ledger("cash-a") == "1930"


# crm#1701: statement files on a manual 1930 account, the bank's feed connected onto 1935 and then moved to 1930, where the
# save merges them.
class TestRowsOfOneBankAccountThatNoImportCompared:
  PLAN = {"set_aside": [{"transaction_id": "feed-1", "twin_transaction_id": "file-1"}], "over_booked_buckets": 0}

  async def test_plans_the_copies_before_the_save_against_the_statement_account_and_sets_them_aside_after(
    self, w: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await w.seed([account("1111")], [("cash-a", "1111", "1935"), ("cash-file", None, "1930")])
    calls: list[tuple[Any, ...]] = []

    async def prepare(*args: Any) -> Any:
      # Planned while the accounts are still apart: nothing saved yet.
      assert w.saves == []
      calls.append(args)
      return self.PLAN

    w.apply.answer = 1
    monkeypatch.setattr(ledger_change, "LEDGER_MOVE_TWINS", LedgerMoveTwins(module="transactions", prepare=prepare, apply=w.apply))

    assert (await w.change(ask("1111", "1930"))).ok
    assert calls == [(w.session, w.company, w.ids["cash-a"], [w.ids["cash-file"]])]
    assert w.apply.last == (w.session, w.company, self.PLAN, {"actor_user_id": str(w.user_id), "correlation_id": w.connection})
    assert len(w.saves) == 1

  @pytest.mark.parametrize(
    ("accounts", "row"),
    [
      # Another synced account of this connection on 1930, even without an IBAN: it trades places, it is never merged.
      pytest.param([account("1111"), account("2222")], ("cash-b", "2222", "1930", {"iban": None}), id="this connection's own"),
      # Another bank account with its own IBAN: never the same account.
      pytest.param([account("1111")], ("cash-other", None, "1930", {"iban": OTHER_IBAN}), id="a bank identity"),
    ],
  )
  async def test_never_compares_with_an_account_that_has_a_bank_identity_or_is_this_connections_own(
    self, w: World, accounts: list[dict[str, Any]], row: tuple[Any, ...]
  ) -> None:
    await w.seed(accounts, [("cash-a", "1111", "1935"), row])
    await w.change(ask("1111", "1930"))
    assert len(w.saves) == 1
    assert w.prepare.calls == []
    assert w.apply.calls == []

  async def test_plans_nothing_on_a_dry_run_or_when_nothing_moves(self, w: World) -> None:
    await w.seed([account("1111")], [("cash-a", "1111", "1935"), ("cash-file", None, "1930")])
    assert (await w.change(ask("1111", "1930"), dry_run=True)).ok
    assert (await w.change(ask("1111", "1935"))).ok
    assert w.prepare.calls == []

  async def test_sets_nothing_aside_when_the_save_is_refused(self, w: World) -> None:
    w.prepare.answer = self.PLAN
    await w.seed([account("1111")], [("cash-a", "1111", "1935"), ("cash-file", None, "1930")])
    w.save_errors = [CashAccountRpcError("BANK_SELECTION_LEDGER_CONFLICT", "23505")]
    outcome = await w.change(ask("1111", "1930"))
    assert (outcome.ok, outcome.code) == (False, "BANK_SELECTION_LEDGER_CONFLICT")
    assert len(w.prepare.calls) == 1
    assert w.apply.calls == []

  @pytest.mark.parametrize("failing", ["prepare", "apply"])
  async def test_never_fails_a_move_because_the_copies_could_not_be_planned_or_set_aside(self, w: World, failing: str) -> None:
    w.prepare.answer = self.PLAN
    getattr(w, failing).answer = RuntimeError("statement timeout")
    await w.seed([account("1111")], [("cash-a", "1111", "1935"), ("cash-file", None, "1930")])
    assert (await w.change(ask("1111", "1930"))).ok
    level, line = {
      "prepare": ("warning", "channel twins not planned for a ledger move"),
      "apply": ("error", "channel twins not set aside after a ledger move"),
    }[failing]
    [(args, fields)] = w.log.calls[level]
    assert args == (line,)
    assert fields["connectionId"] == w.connection


# crm#1683: the account's own row is the invoice payee, and the move lands on the statement account already on 1930, so the
# save carries the payee details there (crm#1445). That part is owner/admin only: a member got the database's generic
# "kontakta supporten" refusal at the save.
class TestAMoveThatCarriesTheInvoicePayeeDetails:
  CASH = [("cash-a", "1111", "1935"), ("cash-file", None, "1930")]

  async def test_tells_a_member_on_the_preview_that_an_owner_or_admin_makes_it_naming_the_account_and_ledger_accounts(self, w: World) -> None:
    await w.seed([account("1111")], self.CASH)
    await w.depends("cash-a", *PAYEE)
    await w.as_member()

    outcome = await w.change(ask("1111", "1930"), dry_run=True)

    assert (outcome.ok, outcome.code) == (False, "BANK_LEDGER_CHANGE_PAYEE_ADMIN_ONLY")
    assert outcome.details == {"required_roles": ["owner", "admin"]}
    assert outcome.message_sv == (
      "Bytet av bankkontot Konto 1111 (Testbanken ••1111) från 1935 till 1930 flyttar också betalningsuppgifterna för fakturor, "
      + "och dem kan bara företagets ägare eller en administratör ändra. Inget sparades. Be en ägare eller administratör att göra bytet."
    )
    assert w.saves == []

  async def test_refuses_a_member_before_anything_is_written(self, w: World) -> None:
    await w.seed([account("1111")], self.CASH)
    await w.depends("cash-a", "invoice-configuration", "reconciliation")
    await w.as_member()
    outcome = await w.change(ask("1111", "1930"))
    assert (outcome.ok, outcome.code) == (False, "BANK_LEDGER_CHANGE_PAYEE_ADMIN_ONLY")
    assert (w.saves, w.prepare.calls, w.bus.events) == ([], [], [])

  async def test_lets_an_owner_or_admin_make_it(self, w: World) -> None:
    await w.seed([account("1111")], self.CASH)
    await w.depends("cash-a", *PAYEE)
    assert (await w.change(ask("1111", "1930"))).ok
    assert w.admin_checks == 1
    assert len(w.saves) == 1
    payee = await w.session.execute(
      text("SELECT c.ledger_account, c.bankgiro FROM invoice_payee_defaults d JOIN cash_accounts c ON c.id = d.cash_account_id WHERE d.company_id = :c"),
      {"c": w.company},
    )
    assert tuple(payee.one()) == ("1930", "123-4567")

  async def test_carries_the_payee_to_the_row_of_the_same_physical_account_on_the_ledger_too(self, w: World) -> None:
    await w.seed([account("1111")], [("cash-a", "1111", "1935")])
    revoked = await w.connect([], status="revoked")
    await w.cash("old-1930", "1111", "1930", bank_connection_id=revoked)
    await w.depends("cash-a", "invoice-default")
    await w.as_member()
    outcome = await w.change(ask("1111", "1930"), dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "BANK_LEDGER_CHANGE_PAYEE_ADMIN_ONLY")

  async def test_reports_a_failed_read_of_the_payee_ties_instead_of_guessing_saving_nothing(self, w: World) -> None:
    await w.seed([account("1111")], self.CASH)
    async with hidden(w.session, "account_reconciliations"):
      outcome = await w.change(ask("1111", "1930"))
      # The caller's transaction survived the failed statement.
      assert await w.ledger("cash-a") == "1935"
    assert (outcome.ok, outcome.code) == (False, "INTERNAL_ERROR")
    assert w.saves == []

  # Not the role's question: the payee stays on its row, or the database refuses the move for everyone with its own sentence.
  @pytest.mark.parametrize(
    ("accounts", "cash", "dependencies", "ledger"),
    [
      pytest.param([account("1111")], CASH, {"cash-a": ["reconciliation"]}, "1930", id="the account has no payee details"),
      pytest.param(
        [account("1111")],
        CASH,
        {"cash-a": PAYEE, "cash-file": ["invoice-configuration"]},
        "1930",
        id="the row on the ledger has payee details of its own",
      ),
      pytest.param([account("1111")], CASH, {"cash-a": [*PAYEE, "invoice-reference"]}, "1930", id="issued invoices name the account"),
      pytest.param(
        [account("1111")],
        [("cash-a", "1111", "1935"), ("kassa", None, "1910")],
        {"cash-a": PAYEE},
        "1910",
        id="the new ledger account can never be printed as payee",
      ),
      pytest.param(
        [account("1111"), account("2222")],
        [("cash-a", "1111", "1935"), ("cash-b", "2222", "1930")],
        {"cash-a": PAYEE},
        "1930",
        id="the account trades places with another account of the connection",
      ),
      pytest.param(
        [account("1111")],
        [("cash-a", "1111", "1935"), ("cash-other", None, "1930", {"iban": OTHER_IBAN})],
        {"cash-a": PAYEE},
        "1930",
        id="the row on the ledger is another bank account",
      ),
      pytest.param([account("1111")], [("cash-a", "1111", "1935")], {"cash-a": PAYEE}, "1930", id="nothing is on the ledger account yet"),
    ],
  )
  async def test_asks_no_role(self, w: World, accounts: Any, cash: Any, dependencies: dict[str, Any], ledger: str) -> None:
    await w.seed(accounts, cash)
    for label, names in dependencies.items():
      await w.depends(label, *names)
    await w.as_member()
    assert (await w.change(ask("1111", ledger), dry_run=True)).ok
    assert w.admin_checks == 0

  async def test_is_a_registered_403(self) -> None:
    entry = get_error_entry("BANK_LEDGER_CHANGE_PAYEE_ADMIN_ONLY")
    assert entry is not None and entry.http_status == 403


class TestChangeCashAccountLedgers:
  # crm#1663: an agent names the accounts by cash_account_id (what gnubok_list_cash_accounts answers), not by the
  # connection's account uid.
  CASH = [("cash-a", "1111", "1947"), ("cash-b", "2222", "1933")]

  async def change(self, w: World, *moves: tuple[str, str], dry_run: bool = False) -> OperationOutcome:
    return await change_cash_account_ledgers(
      w.ctx, [{"cash_account_id": w.ids.get(label, label), "ledger_account": ledger} for label, ledger in moves], dry_run=dry_run
    )

  async def test_resolves_the_cash_accounts_to_their_connection_and_moves_them_like_the_dashboard_does(self, w: World) -> None:
    await w.seed([account("1111"), account("2222")], self.CASH, aggregator="enable_banking")
    await w.bank_rows("cash-a", booked=4, unbooked=20)
    outcome = await self.change(w, ("cash-a", "1945"), dry_run=True)
    assert outcome.ok and outcome.dry_run
    assert outcome.preview["connection_id"] == w.connection
    [move] = outcome.preview["moves"]
    assert {k: move[k] for k in ("cash_account_id", "from_ledger", "to_ledger", "booked_rows", "unbooked_rows")} == {
      "cash_account_id": w.ids["cash-a"],
      "from_ledger": "1947",
      "to_ledger": "1945",
      "booked_rows": 4,
      "unbooked_rows": 20,
    }
    assert w.saves == []
    # The admin gate runs on a dry run too, so a stage is refused up front.
    assert w.admin_checks == 1

  async def test_commits_through_the_same_save_as_the_dashboard(self, w: World) -> None:
    await w.seed([account("1111"), account("2222")], self.CASH)
    outcome = await self.change(w, ("cash-a", "1945"))
    assert [m["to_ledger"] for m in outcome.data["moves"]] == ["1945"]
    assert selection("1111", "1945") in w.selections
    assert await w.ledger("cash-a") == "1945"

  async def test_is_owner_admin_only(self, w: World) -> None:
    await w.seed([account("1111")], self.CASH[:1])
    await w.as_member()
    outcome = await self.change(w, ("cash-a", "1945"), dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "FORBIDDEN")
    assert outcome.message_sv == "Bara företagets ägare eller en administratör kan byta bokföringskonto på ett bankkonto."
    assert w.saves == []

  async def test_refuses_an_unknown_account_one_no_bank_connection_syncs_and_accounts_of_two_connections(self, w: World) -> None:
    await w.seed([account("1111")], [("cash-a", "1111", "1947"), ("cash-manual", None, "1940")])
    other = await w.connect([account("9999")])
    await w.cash("cash-other", "9999", "1932", bank_connection_id=other)
    w.ids["nope"] = str(uuid4())

    missing = await self.change(w, ("nope", "1945"))
    assert (missing.ok, missing.code) == (False, "CASH_ACCOUNT_NOT_FOUND")
    for moves, reason in (
      ([("cash-manual", "1945")], "not_bank_connected"),
      ([("cash-a", "1945"), ("cash-other", "1941")], "several_connections"),
      ([("cash-a", "1945"), ("cash-a", "1941")], "duplicate_account"),
    ):
      refused = await self.change(w, *moves)
      assert (refused.ok, refused.code, refused.details["reason"]) == (False, "VALIDATION_ERROR", reason)


# crm#1702: the save meets CASH_ACCOUNT_OPERATION_BUSY while another write to the company's bank rows holds the lock the bank
# guards take without waiting. The save was rolled back, so it is tried again, as the other bank-row writers do, and only a
# lock that stays taken reaches the dialog, with its own sentence.
class TestWhileTheBankRowsAreBusy:
  @pytest_asyncio.fixture
  async def attempts(self, w: World, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[list[int]]:
    """How many saves the database refuses, `[n]`: the statement the bank guards raise."""
    monkeypatch.setattr(CASH_ACCOUNT_BUSY_RETRY, "delays_ms", (0, 0, 0, 0))
    refusals = [0]
    real = configuration.save_bank_account_selection_rpc

    async def rpc(session: AsyncSession, *args: Any) -> Any:
      if refusals[0]:
        refusals[0] -= 1
        await session.execute(text("DO $$ BEGIN RAISE EXCEPTION 'CASH_ACCOUNT_OPERATION_BUSY' USING ERRCODE = 'PT409'; END $$"))
      return await real(session, *args)

    monkeypatch.setattr(configuration, "save_bank_account_selection_rpc", rpc)
    await w.seed([account("1111", name="Företagskonto")], [("cash-1", "1111", "1935")], aggregator="enable_banking")
    yield refusals

  async def test_saves_again_when_the_first_save_meets_the_busy_lock_and_the_move_goes_through(self, w: World, attempts: list[int]) -> None:
    attempts[0] = 1
    outcome = await w.change(ask("1111", "1930"))
    assert [(m["from_ledger"], m["to_ledger"]) for m in outcome.data["moves"]] == [("1935", "1930")]
    assert len(w.saves) == 2
    # Both attempts carry the same snapshot token: a refused save changed nothing.
    assert w.saves[0]["token"] == w.saves[1]["token"]
    assert len(w.bus.events) == 1
    assert await w.ledger("cash-1") == "1930"

  async def test_answers_busy_with_its_own_sentence_when_the_lock_stays_taken_not_the_generic_transient_text(self, w: World, attempts: list[int]) -> None:
    attempts[0] = 99
    outcome = await w.change(ask("1111", "1930"))
    assert (outcome.ok, outcome.code) == (False, "CASH_ACCOUNT_OPERATION_BUSY")
    # The first try plus one per configured wait.
    assert len(w.saves) == 1 + len(CASH_ACCOUNT_BUSY_RETRY.delays_ms)
    assert w.bus.events == []

    response = agent_service.session_failure_response(outcome, w.log, "req-1")
    error = json.loads(bytes(response.body))["error"]
    busy, transient = get_error_entry("CASH_ACCOUNT_OPERATION_BUSY"), get_error_entry("TRANSIENT_ERROR")
    assert busy is not None and transient is not None
    assert response.status_code == 409
    assert (error["code"], error["message"]) == ("CASH_ACCOUNT_OPERATION_BUSY", busy.message_sv)
    assert error["message"] != transient.message_sv

  async def test_answers_a_refusal_that_is_not_the_busy_lock_at_once_without_saving_again(self, w: World, attempts: list[int]) -> None:
    w.save_errors = [CashAccountRpcError("BANK_CONFIGURATION_CHANGED", "PT409")]
    outcome = await w.change(ask("1111", "1930"))
    assert (outcome.ok, outcome.code) == (False, "BANK_CONFIGURATION_CHANGED")
    assert len(w.saves) == 1

  async def test_never_saves_on_a_dry_run_busy_or_not(self, w: World, attempts: list[int]) -> None:
    attempts[0] = 1
    outcome = await w.change(ask("1111", "1930"), dry_run=True)
    assert outcome.ok and outcome.dry_run
    assert w.saves == []
