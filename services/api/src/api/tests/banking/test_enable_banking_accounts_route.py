"""Port of src/extensions/general/enable-banking/__tests__/accounts-route.test.ts (56 cases, 61 rows): PATCH
/extensions/ext/enable-banking/accounts, the account selection, the per-account ledger mapping and the inline initial
backfill.

As in the TS, syncAccountTransactions, the shared sync lease claim, the ledger allocator (resolvePsd2LedgerAccount),
getRevokedConnectionIds and the unattended reconciliation sweep are replaced, and so are the two RPCs the TS
stubbed: save_bank_account_selection (the same echo of the selection the TS stub returned) and
persist_bank_sync_result. The configuration read is the real one: the connection, the other connections, the
company's cash_accounts rows and its chart rows are real rows (the TS's queued answers), and the snapshot token is the
real configuration token. The test companies have no chart rows unless a case adds them.
"""

import json
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.cash_accounts import configuration
from api.cash_accounts import service as cash_accounts_service
from api.cash_accounts.manage import CashAccountRpcError
from api.models.user import User
from api.open_banking import sync
from api.open_banking import sync_lease as lease
from api.reconciliation import service as reconciliation
from api.reconciliation.unattended_sweep import UnattendedSweepResult
from api.sie import service as sie_service
from api.tests.banking.conftest import insert_cash_account, set_role, sync_mapped_accounts
from api.tests.banking.enable_banking_harness import PERSON_HEADERS, Gates, body_of, make_ctx, make_request, route
from api.tests.banking.enable_banking_harness import gates as gates
from api.tests.banking.test_enable_banking_callback_e2e import build_sie_account_rows
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.transactions import bank_sync
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ACCOUNTS = route("PATCH", "/accounts")
ALLOCATOR_DEFAULTS = {"SEK": "1930", "EUR": "1932", "USD": "1933", "GBP": "1934"}


class Harness:
  def __init__(self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User) -> None:
    self.session = session
    self.company = company
    self.user = user
    self.ids: dict[str, str] = {}
    self.order: list[str] = []
    self.sync_calls: list[tuple[Any, ...]] = []
    self.sync_result: Any = None
    self.sync_error: Exception | None = None
    self.claim_calls: list[tuple[Any, ...]] = []
    self.claim_result: Any = True
    self.claim_error: Exception | None = None
    self.allocate_calls: list[tuple[Any, ...]] = []
    self.allocate_impl: Any = self._default_allocate
    self.revoked_calls: list[tuple[Any, ...]] = []
    self.revoked: set[str] = set()
    self.sweep_calls: list[dict[str, Any]] = []
    self.sweep_result = UnattendedSweepResult()
    self.sweep_error: Exception | None = None
    self.selection_calls: list[dict[str, Any]] = []
    self.selection_receipts: list[dict[str, Any]] = []
    self.selection_error: Exception | None = None
    self.returned_accounts: list[dict[str, Any]] | None = None
    self.persist_calls: list[dict[str, Any]] = []
    self.persist_error: Exception | None = None

    async def sync_account_transactions(*args: Any) -> Any:
      self.order.append("sync")
      self.sync_calls.append(args)
      if self.sync_error is not None:
        raise self.sync_error
      return self.sync_result

    async def claim_sync_lease(_session: Any, connection_id: str, now: float, *_: Any) -> bool:
      self.order.append("claim")
      self.claim_calls.append((connection_id, now))
      if self.claim_error is not None:
        raise self.claim_error
      return self.claim_result

    async def resolve_psd2_ledger_account(_session: Any, company_id: Any, user_id: Any, input_: dict[str, Any]) -> Any:
      self.allocate_calls.append((str(company_id), str(user_id), dict(input_, exclude=set(input_.get("exclude") or ()))))
      ledger = await self.allocate_impl(input_)
      if not ledger:
        return None
      if isinstance(ledger, dict):
        return ledger
      return {"ledgerAccount": ledger, "reuseCashAccountId": None, "source": "allocated"}

    async def get_revoked_connection_ids(_session: Any, company_id: Any, connection_ids: Any, **_: Any) -> set[str]:
      self.revoked_calls.append((str(company_id), list(connection_ids)))
      return {self.ids[label] for label in self.revoked}

    async def run_unattended_sweep(_session: Any, company_id: Any, user_id: Any, **options: Any) -> UnattendedSweepResult:
      self.sweep_calls.append({"companyId": str(company_id), "userId": str(user_id), **options})
      if self.sweep_error is not None:
        raise self.sweep_error
      return self.sweep_result

    async def save_rpc(
      _session: Any, company_id: Any, user_id: Any, connection_id: Any, token: Any, selections: Any, chart_accounts: Any, initial_sync: Any
    ) -> Any:
      self.selection_calls.append(
        {
          "p_company_id": str(company_id),
          "p_user_id": str(user_id),
          "p_connection_id": str(connection_id),
          "p_expected_token": token,
          "p_selections": selections,
          "p_chart_accounts": chart_accounts,
          "p_initial_sync": initial_sync,
        }
      )
      if self.selection_error is not None:
        raise self.selection_error
      row = (await session.execute(text("SELECT status, accounts_data FROM bank_connections WHERE id = :id"), {"id": connection_id})).one()
      stored = row[1] if not isinstance(row[1], str) else json.loads(row[1])
      if self.returned_accounts is not None:
        accounts = self.returned_accounts
      else:
        accounts = []
        for account in stored:
          selected = next(s for s in selections if s["uid"] == account["uid"])
          saved = {**account, "enabled": selected["enabled"]}
          saved.pop("ledger_account", None)
          if selected.get("ledger_account"):
            saved["ledger_account"] = selected["ledger_account"]
          if saved["enabled"]:
            for key in ("claimed_by_company_id", "claimed_by_company_name", "deselected_elsewhere"):
              saved.pop(key, None)
          accounts.append(saved)
      status = "active" if row[0] == "pending_selection" else row[0]
      self.selection_receipts.append({"status": status, "accounts_data": accounts})
      return {"status": status, "accounts": accounts}

    async def persist_rpc(
      _session: Any, company_id: Any, connection_id: Any, session_id: Any, started: Any, completed: Any, accounts: Any, initial: Any
    ) -> Any:
      self.persist_calls.append(
        {
          "p_company_id": str(company_id),
          "p_connection_id": str(connection_id),
          "p_session_id": session_id,
          "p_started_at": started,
          "p_completed_at": completed,
          "p_accounts": accounts,
          "p_initial_sync": initial,
        }
      )
      if self.persist_error is not None:
        raise self.persist_error
      return {"applied": True}

    monkeypatch.setattr(sync, "sync_account_transactions", sync_account_transactions)
    monkeypatch.setattr(lease, "claim_sync_lease", claim_sync_lease)
    monkeypatch.setattr(cash_accounts_service, "resolve_psd2_ledger_account", resolve_psd2_ledger_account)
    monkeypatch.setattr(cash_accounts_service, "get_revoked_connection_ids", get_revoked_connection_ids)
    monkeypatch.setattr(reconciliation, "run_unattended_reconciliation_sweep", run_unattended_sweep)
    monkeypatch.setattr(configuration, "save_bank_account_selection_rpc", save_rpc)
    monkeypatch.setattr(bank_sync, "persist_bank_sync_result_rpc", persist_rpc)
    fake_if_stubbed(monkeypatch, sie_service, "build_sie_account_rows", build_sie_account_rows)

  async def _default_allocate(self, input_: dict[str, Any]) -> str | None:
    """The allocator stand-in: the currency default first, then the next free 1931-1959 slot (skipping the other
    currency defaults)."""
    preferred = ALLOCATOR_DEFAULTS.get(input_["currency"].upper(), "1930")
    exclude = input_.get("exclude") or set()
    if preferred not in exclude:
      return preferred
    reserved = set(ALLOCATOR_DEFAULTS.values())
    for n in range(1931, 1960):
      if str(n) not in reserved and str(n) not in exclude:
        return str(n)
    return None

  def id(self, label: str) -> str:
    if label not in self.ids:
      self.ids[label] = str(uuid4())
    return self.ids[label]

  async def connection(self, label: str = "conn-1", *, status: str, accounts_data: list[dict[str, Any]], **columns: Any) -> str:
    values: dict[str, Any] = {
      "id": self.id(label),
      "user_id": self.user.id,
      "company_id": self.company,
      "bank_name": "Test bank",
      "status": status,
      "session_id": f"session-{label}" if status != "revoked" else None,
      "accounts_data": json.dumps(accounts_data),
      **columns,
    }
    cols = ", ".join(values)
    binds = ", ".join("CAST(:accounts_data AS jsonb)" if k == "accounts_data" else f":{k}" for k in values)
    await self.session.execute(text(f"INSERT INTO bank_connections ({cols}) VALUES ({binds})"), values)
    return values["id"]

  async def cash_row(self, *, ledger_account: str, external_uid: str | None, connection: str | None, label: str | None = None, **columns: Any) -> str:
    if connection is not None and connection not in self.ids:
      await self.connection(connection, status="active", accounts_data=[])
    row_id = await insert_cash_account(
      self.session,
      self.company,
      ledger_account=ledger_account,
      id=UUID(self.id(label)) if label else None,
      external_uid=external_uid,
      bank_connection_id=UUID(self.ids[connection]) if connection else None,
      source="enable_banking" if connection else "manual",
      **columns,
    )
    if label:
      self.ids[label] = str(row_id)
    return str(row_id)

  async def chart(self, *numbers: str) -> None:
    await sync_mapped_accounts(self.session, self.company, self.user.id, [{"targetAccount": n, "targetName": f"Bank {n}"} for n in numbers], False)

  async def patch(self, body: Any, ctx: Any = None, *, headers: dict[str, str] | None = None) -> Any:
    if ctx is None:
      ctx, self.log, self.emit = make_ctx(self.session, self.company, self.user.id)
    self.ctx = ctx
    if isinstance(body, dict) and body.get("connection_id") in self.ids:
      body = {**body, "connection_id": self.ids[body["connection_id"]]}
    return await ACCOUNTS(make_request("PATCH", "/accounts", body, headers=headers), ctx)

  def selections(self, call: int = 0) -> list[dict[str, Any]]:
    return self.selection_calls[call]["p_selections"]

  def written(self, receipt: int = 0) -> dict[str, dict[str, Any]]:
    return {a["uid"]: a for a in self.selection_receipts[receipt]["accounts_data"]}

  async def token(self) -> str:
    return await configuration.bank_configuration_token(self.session, self.company)


@pytest.fixture
def h(monkeypatch: pytest.MonkeyPatch, gates: Gates, session: AsyncSession, company: UUID, user: User) -> Harness:
  return Harness(monkeypatch, session, company, user)


def sync_result(**overrides: Any) -> dict[str, Any]:
  return {"requestedFromDate": "2026-01-01", "historyNarrowed": False, "imported": 0, "duplicates": 0, "errors": 0, **overrides}


ISO_DAY = r"^\d{4}-\d{2}-\d{2}$"


class TestPatchAccounts:
  async def test_returns_400_when_connection_id_missing(self, h: Harness) -> None:
    assert (await h.patch({"enabled_uids": ["acc-1"]})).status_code == 400

  async def test_returns_400_when_enabled_uids_is_empty(self, h: Harness) -> None:
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": []})
    assert res.status_code == 400
    assert "Välj minst ett konto" in body_of(res)["error"]

  async def test_returns_400_when_enabled_uids_contains_unknown_uid(self, h: Harness) -> None:
    await h.connection(
      status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}, {"uid": "acc-2", "currency": "SEK", "enabled": True}]
    )
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1", "acc-bogus"]})
    assert res.status_code == 400
    assert body_of(res)["unknown_uids"] == ["acc-bogus"]

  async def test_returns_404_when_connection_not_found(self, h: Harness) -> None:
    res = await h.patch({"connection_id": str(uuid4()), "enabled_uids": ["acc-1"]})
    assert res.status_code == 404

  async def test_returns_409_for_an_obsolete_configuration_without_emitting_an_event_or_starting_sync(self, h: Harness) -> None:
    h.selection_error = CashAccountRpcError("BANK_CONFIGURATION_CHANGED", "PT409")
    await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"]})
    assert res.status_code == 409
    assert len(h.selection_calls) == 1
    assert h.emit.events == []
    assert h.sync_calls == []

  @pytest.mark.parametrize(
    ("code", "message", "status", "pattern"),
    [
      ("PT409", "BANK_CONFIGURATION_CHANGED", 409, "ändrades medan du valde konton"),
      ("23514", "CASH_ACCOUNT_KEEPER_IDENTITY_CONFLICT", 409, "annat bankkonto"),
      ("23514", "BANK_SELECTION_LEDGER_CONFLICT", 400, "samma bokföringskonto"),
      ("23505", "CASH_ACCOUNT_LEDGER_CLAIMED", 409, "annan bankanslutning"),
      ("23514", "BANK_SELECTION_YIELD_HAS_HISTORY", 409, "inte synkas men har transaktioner"),
    ],
  )
  async def test_answers_a_refused_save_with_its_own_code_and_a_readable_swedish_message(
    self, code: str, message: str, status: int, pattern: str, h: Harness
  ) -> None:
    h.selection_error = CashAccountRpcError(message, code)
    await h.chart("1930")
    await h.connection(status="active", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True, "ledger_account": "1930"}])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"]})
    assert res.status_code == status
    body = body_of(res)
    assert body["error"]["code"] == message
    assert pattern in body["error"]["message"]
    assert h.emit.events == []
    assert h.sync_calls == []

  @pytest.mark.parametrize("failure", ["exhausted", "failed"])
  async def test_does_not_save_or_sync_when_ledger_preparation_fails(self, failure: str, h: Harness) -> None:
    async def exhausted(_input: Any) -> None:
      return None

    async def failed(_input: Any) -> None:
      raise RuntimeError("Lookup unavailable")

    h.allocate_impl = exhausted if failure == "exhausted" else failed
    await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"]})
    assert res.status_code == (409 if failure == "exhausted" else 500)
    assert h.allocate_calls[0][:2] == (str(h.company), str(h.user.id))
    assert h.allocate_calls[0][2]["prepareOnly"] is True
    assert h.selection_calls == []
    assert h.emit.events == []
    assert h.sync_calls == []

  async def test_starts_backfill_using_the_current_accounts_returned_by_the_atomic_save(self, h: Harness) -> None:
    h.sync_result = sync_result()
    fresh = {"uid": "acc-1", "currency": "SEK", "enabled": True, "ledger_account": "1930", "balance": 987, "dedup_scope": "fresh-scope"}
    h.returned_accounts = [fresh]
    await h.chart("1930")
    await h.connection(status="pending_selection", accounts_data=[{**fresh, "balance": 1, "dedup_scope": "old-scope"}])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"]})
    assert res.status_code == 200
    assert h.sync_calls[0][4]["balance"] == 987
    assert h.sync_calls[0][4]["dedup_scope"] == "fresh-scope"

  async def test_hands_the_person_who_picked_the_accounts_to_the_first_import(self, h: Harness) -> None:
    h.sync_result = sync_result()
    await h.chart("1930")
    await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True, "ledger_account": "1930"}])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"]}, headers=PERSON_HEADERS)
    assert res.status_code == 200
    signer = h.sync_calls[0][8]["signer"]
    assert (signer["ipAddress"], signer["userAgent"]) == ("203.0.113.7", "Mozilla/5.0 test")

  async def test_does_not_reuse_another_currency_cash_row_sharing_an_iban(self, h: Harness) -> None:
    await h.connection(status="active", accounts_data=[{"uid": "acc-1", "currency": "SEK", "iban": "SE1234", "enabled": True}])
    await h.cash_row(label="eur-row", iban="SE1234", currency="EUR", ledger_account="1932", connection="old-connection", external_uid="old-uid")
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"]})
    assert res.status_code == 200
    assert h.selections() == [{"uid": "acc-1", "enabled": True, "currency": "SEK", "ledger_account": "1930", "reuse_cash_account_id": None}]

  async def test_returns_400_when_connection_is_in_an_invalid_status(self, h: Harness) -> None:
    await h.connection(status="expired", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    assert (await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"]})).status_code == 400

  async def test_flips_status_to_active_and_writes_per_account_enabled_flags(self, h: Harness) -> None:
    await h.connection(
      status="pending_selection",
      accounts_data=[
        {"uid": "acc-1", "currency": "SEK", "enabled": True, "name": "Företag"},
        {"uid": "acc-2", "currency": "SEK", "enabled": True, "name": "Privat"},
        {"uid": "acc-3", "currency": "SEK", "enabled": True, "name": "Spar"},
      ],
    )
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1", "acc-3"]})
    assert res.status_code == 200
    body = body_of(res)
    assert (body["success"], body["enabled_count"], body["total_count"]) == (True, 2, 3)
    # The atomic save returns the selected accounts before initial backfill.
    assert h.selection_receipts[0]["status"] == "active"
    written = h.written()
    assert len(written) == 3
    assert written["acc-1"]["enabled"] is True
    assert written["acc-2"]["enabled"] is False
    assert written["acc-3"]["enabled"] is True
    # Disabled accounts are kept in the row so the user can re-enable later.
    assert written["acc-2"]["name"] == "Privat"


class TestMirrorCardAccount:
  """Svea's BOKIO_Debit_Business / SVEA_MQ_Debit_B2B (issue #2565): no IBAN, no BBAN, and an opposite-sign twin of
  every card purchase on the main account. The save is what makes "never switched on" a rule."""

  MAIN = {"uid": "acc-main", "currency": "SEK", "enabled": True, "name": "Testbrand AB", "iban": "SE1234"}

  async def test_keeps_it_off_and_unmapped_even_when_the_request_selects_it(self, h: Harness) -> None:
    await h.connection(
      status="pending_selection", accounts_data=[self.MAIN, {"uid": "acc-card", "currency": "SEK", "enabled": False, "name": "BOKIO_Debit_Business"}]
    )
    # A ledger for the card is dropped with it, so it cannot fail the chart check either (no chart rows exist).
    res = await h.patch(
      {"connection_id": "conn-1", "enabled_uids": ["acc-main", "acc-card"], "account_mappings": [{"uid": "acc-card", "ledger_account": "1935"}]}
    )
    assert res.status_code == 200
    body = body_of(res)
    assert (body["enabled_count"], body["total_count"]) == (1, 2)
    selections = {s["uid"]: s for s in h.selections()}
    assert selections["acc-card"]["enabled"] is False
    assert "ledger_account" not in selections["acc-card"]
    assert selections["acc-main"]["enabled"] is True

  async def test_turns_one_that_was_switched_on_before_this_rule_off_keeping_its_ledger(self, h: Harness) -> None:
    await h.connection(
      status="active",
      accounts_data=[self.MAIN, {"uid": "acc-card", "currency": "SEK", "enabled": True, "name": "SVEA_MQ_Debit_B2B", "ledger_account": "1935"}],
    )
    await h.cash_row(label="card-row", external_uid="acc-card", connection="conn-1", ledger_account="1935", currency="SEK", enabled=True)
    # The picker pre-checks an account that is on, so it arrives selected.
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-main", "acc-card"]})
    assert res.status_code == 200
    card = next(s for s in h.selections() if s["uid"] == "acc-card")
    assert (card["enabled"], card["ledger_account"]) == (False, "1935")

  async def test_returns_400_when_it_is_the_only_account_selected(self, h: Harness) -> None:
    await h.connection(
      status="pending_selection", accounts_data=[self.MAIN, {"uid": "acc-card", "currency": "SEK", "enabled": False, "name": "SVEA_MQ_Debit_B2B"}]
    )
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-card"]})
    assert res.status_code == 400
    assert h.selection_calls == []

  async def test_leaves_a_real_account_with_the_same_label_alone(self, h: Harness) -> None:
    await h.connection(
      status="pending_selection",
      accounts_data=[{"uid": "acc-real", "currency": "SEK", "enabled": False, "name": "BOKIO_Debit_Business", "bban": "12345678901"}],
    )
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-real"]})
    assert res.status_code == 200
    assert [(s["uid"], s["enabled"]) for s in h.selections()] == [("acc-real", True)]


class TestSelectionEdits:
  async def test_allows_re_selection_on_an_already_active_connection(self, h: Harness) -> None:
    await h.connection(
      status="active", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}, {"uid": "acc-2", "currency": "SEK", "enabled": False}]
    )
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-2"]})
    assert res.status_code == 200
    written = h.written(-1)
    assert written["acc-1"]["enabled"] is False
    assert written["acc-2"]["enabled"] is True

  async def test_submits_the_snapshot_token_and_selection_without_a_caller_controlled_status(self, h: Harness) -> None:
    connection_id = await h.connection(
      status="active", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}, {"uid": "acc-2", "currency": "SEK", "enabled": False}]
    )
    token = await h.token()
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-2"]})
    assert res.status_code == 200
    assert len(h.selection_calls) == 1
    call = h.selection_calls[0]
    assert (call["p_expected_token"], call["p_company_id"], call["p_connection_id"]) == (token, str(h.company), connection_id)
    assert "status" not in call

  async def test_returns_400_when_enabled_uids_exceeds_the_per_connection_cap(self, h: Harness) -> None:
    await h.connection(status="pending_selection", accounts_data=[])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": [f"acc-{i}" for i in range(51)]})
    assert res.status_code == 400
    assert "Max 50 konton" in body_of(res)["error"]

  async def test_emits_bank_connection_account_selection_changed_after_a_successful_update(self, h: Harness) -> None:
    connection_id = await h.connection(
      status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}, {"uid": "acc-2", "currency": "SEK", "enabled": True}]
    )
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"]})
    assert res.status_code == 200
    [emitted] = h.emit.wire()
    assert emitted["type"] == "bank_connection.account_selection_changed"
    payload = emitted["payload"]
    assert payload["connectionId"] == connection_id
    assert (payload["previousStatus"], payload["newStatus"]) == ("pending_selection", "active")
    assert (payload["enabledCount"], payload["totalCount"]) == (1, 2)
    assert (payload["userId"], payload["companyId"]) == (str(h.user.id), str(h.company))


async def _sie_import(session: AsyncSession, company: UUID, user: User) -> None:
  """A completed SIE import whose fiscal year reaches into the backfill window (the TS's sieImportRow)."""
  await session.execute(
    text("""INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status, fiscal_year_start, fiscal_year_end)
             VALUES (:c, :u, 'books.se', :hash, 4, 'completed', :start, :end)"""),
    {"c": company, "u": user.id, "hash": uuid4().hex, "start": date.today() - timedelta(days=365), "end": date.today() + timedelta(days=30)},
  )


class TestInlineInitialBackfill:
  async def test_runs_inline_sync_on_pending_selection_to_active_and_writes_initial_sync_metadata(self, h: Harness) -> None:
    h.sync_result = sync_result(imported=47, duplicates=3, returnedMinBookingDate="2026-02-15", returnedMaxBookingDate="2026-05-13")
    connection_id = await h.connection(
      status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}, {"uid": "acc-2", "currency": "EUR", "enabled": True}]
    )
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1", "acc-2"], "initial_lookback_days": 90})
    assert res.status_code == 200
    body = body_of(res)
    # The backfill summary is surfaced to the UI so the user sees what the bank returned.
    summary = body["initial_sync"]
    assert (summary["imported"], summary["duplicates"]) == (94, 6)
    assert (summary["returned_min_date"], summary["returned_max_date"]) == ("2026-02-15", "2026-05-13")
    assert __import__("re").match(ISO_DAY, summary["requested_from"])
    assert "initial_sync_error" not in body
    # syncAccountTransactions once per enabled account with strategy=longest.
    assert len(h.sync_calls) == 2
    first = h.sync_calls[0]
    assert (first[1], first[2], first[3], first[4]["uid"]) == (str(h.company), str(h.user.id), connection_id, "acc-1")
    assert first[8] == {"strategy": "longest", "bankName": "Test bank"}
    # Configuration is written once; results go through the shared persistence.
    assert len(h.selection_receipts) == 1
    assert h.selection_receipts[0]["status"] == "active"
    [persisted] = h.persist_calls
    assert (persisted["p_company_id"], persisted["p_connection_id"]) == (str(h.company), connection_id)
    assert isinstance(persisted["p_completed_at"], str)
    initial = persisted["p_initial_sync"]
    assert (initial["returned_min"], initial["returned_max"], initial["lookback_days"]) == ("2026-02-15", "2026-05-13", 90)

  async def test_answers_a_first_import_the_bank_had_not_finished_as_incomplete_and_leaves_it_owed(self, h: Harness) -> None:
    # PH 195: 100 empty pages, each with a continuation key, and the first import was stamped complete with nothing in it.
    h.sync_result = sync_result(truncated=True)
    connection_id = await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"], "initial_lookback_days": 365})
    assert res.status_code == 200
    body = body_of(res)
    assert body["success"] is True
    assert "initial_sync" not in body
    assert body["initial_sync_error"] == "initial_sync_incomplete"
    # What came is stored, but the first import is not completed: the cron owes it.
    [persisted] = h.persist_calls
    assert (persisted["p_connection_id"], persisted["p_initial_sync"]) == (connection_id, None)

  async def test_suppresses_auto_categorization_and_reconciles_per_ledger_account_on_sie_overlap(self, h: Harness, session: AsyncSession) -> None:
    oldest = (datetime.now(UTC) - timedelta(days=200)).date().isoformat()
    h.sync_result = sync_result(imported=22, returnedMinBookingDate=oldest, returnedMaxBookingDate="2026-05-06")
    h.sweep_result = UnattendedSweepResult(applied=5, skipped_below_threshold=1)
    await h.chart("1930")
    await _sie_import(session, h.company, h.user)
    await h.connection(
      status="pending_selection",
      # ledger_account preset on the stored account: no account_mappings, so the chart/collision validation stays out.
      accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True, "ledger_account": "1930"}, {"uid": "acc-2", "currency": "EUR", "enabled": True}],
    )
    # The request window opens 90 days back; the bank over-returned history from 200 days back.
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1", "acc-2"], "initial_lookback_days": 90})
    assert res.status_code == 200
    body = body_of(res)
    # Auto-categorization is suppressed: mapping rules would double-book the already-imported period.
    assert h.sync_calls[0][8] == {"skipAutoCategorization": True, "strategy": "longest", "bankName": "Test bank"}
    # One sweep over the synced ledger accounts only, each in its own cash-account scope, never the pooled form
    # (#1290/#1298); the EUR account got '1932' from the allocator. The bank over-returned history: the window opens at
    # the oldest returned booking date, not the requested 90-day fromDate.
    [sweep] = h.sweep_calls
    assert __import__("re").match(ISO_DAY, sweep.pop("date_to"))
    assert sweep == {"companyId": str(h.company), "userId": str(h.user.id), "date_from": oldest, "ledger_accounts": ["1930", "1932"]}
    assert body["initial_sync"]["auto_matched"] == 5

  async def test_runs_no_reconciliation_sweep_and_keeps_categorization_on_without_sie_overlap(self, h: Harness) -> None:
    h.sync_result = sync_result(imported=10, returnedMinBookingDate="2026-05-01", returnedMaxBookingDate="2026-05-13")
    await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"], "initial_lookback_days": 90})
    assert res.status_code == 200
    assert h.sync_calls[0][8] == {"strategy": "longest", "bankName": "Test bank"}
    assert h.sweep_calls == []
    assert body_of(res)["initial_sync"]["auto_matched"] == 0

  async def test_gives_viewers_raw_insert_only_and_no_sweep_even_with_sie_overlap(self, h: Harness, session: AsyncSession) -> None:
    h.sync_result = sync_result(imported=5, returnedMinBookingDate="2026-05-01", returnedMaxBookingDate="2026-05-13")
    await _sie_import(session, h.company, h.user)
    await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    # The membership row is the TS's membershipRow { role: 'viewer' }; the save RPC (replaced) checked the writer.
    await set_role(session, h.company, h.user.id, "viewer")
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"], "initial_lookback_days": 90})
    assert res.status_code == 200
    assert h.sync_calls[0][8] == {"skipAutoCategorization": True, "rawInsertOnly": True, "strategy": "longest", "bankName": "Test bank"}
    assert h.sweep_calls == []

  async def test_keeps_the_backfill_successful_when_the_reconciliation_sweep_throws(self, h: Harness, session: AsyncSession) -> None:
    h.sync_result = sync_result(imported=8, returnedMinBookingDate="2026-05-01", returnedMaxBookingDate="2026-05-13")
    h.sweep_error = RuntimeError("recon exploded")
    await _sie_import(session, h.company, h.user)
    await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"], "initial_lookback_days": 90})
    assert res.status_code == 200
    body = body_of(res)
    assert len(h.sweep_calls) == 1
    assert (body["initial_sync"]["imported"], body["initial_sync"]["auto_matched"]) == (8, 0)
    assert "initial_sync_error" not in body

  async def test_does_not_run_inline_sync_when_the_connection_is_already_active(self, h: Harness) -> None:
    h.sync_result = sync_result(imported=99, returnedMinBookingDate="2026-01-01", returnedMaxBookingDate="2026-05-13")
    await h.connection(
      status="active", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}, {"uid": "acc-2", "currency": "SEK", "enabled": False}]
    )
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-2"]})
    assert res.status_code == 200
    body = body_of(res)
    assert "initial_sync" not in body
    assert "initial_sync_error" not in body
    assert h.sync_calls == []
    # No backfill, so no lease: a selection edit leaves the syncs alone.
    assert h.claim_calls == []
    assert len(h.selection_receipts) == 1

  async def test_claims_the_lease_on_the_connection_before_the_backfill_starts_then_runs_it(self, h: Harness) -> None:
    h.sync_result = sync_result(imported=5, returnedMinBookingDate="2026-02-01", returnedMaxBookingDate="2026-05-13")
    connection_id = await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"]})
    assert res.status_code == 200
    body = body_of(res)
    assert body["initial_sync"]["imported"] == 5
    assert "initial_sync_error" not in body
    assert len(h.claim_calls) == 1
    assert h.claim_calls[0][0] == connection_id
    assert isinstance(h.claim_calls[0][1], float)
    assert len(h.sync_calls) == 1
    assert h.order.index("claim") < h.order.index("sync")
    assert h.persist_calls[0]["p_connection_id"] == connection_id
    assert isinstance(h.persist_calls[0]["p_initial_sync"], dict)

  async def test_leaves_the_backfill_to_the_cron_when_another_sync_holds_the_lease(self, h: Harness) -> None:
    h.claim_result = False
    await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"]})
    # Answered like the timeout: the save stands, the cron runs the import.
    assert res.status_code == 200
    body = body_of(res)
    assert body["success"] is True
    assert "initial_sync" not in body
    assert body["initial_sync_error"] == "initial_sync_deferred"
    assert h.sync_calls == []
    assert h.persist_calls == []
    assert len(h.selection_receipts) == 1
    assert h.selection_receipts[0]["status"] == "active"
    assert h.log.calls["error"] == []

  async def test_does_not_run_the_backfill_without_the_lease_when_the_claim_itself_fails(self, h: Harness) -> None:
    h.claim_error = RuntimeError("lease write failed")
    connection_id = await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"]})
    assert res.status_code == 200
    body = body_of(res)
    assert body["success"] is True
    assert body["initial_sync_error"] == "initial_sync_deferred"
    assert h.sync_calls == []
    assert h.selection_receipts[0]["status"] == "active"
    assert any(
      "Could not claim the sync lease" in message and fields["connectionId"] == connection_id and fields["message"] == "lease write failed"
      for message, fields in h.log.calls["warn"]
    )

  async def test_still_flips_status_to_active_when_inline_sync_fails_surfacing_initial_sync_error(self, h: Harness) -> None:
    h.sync_error = RuntimeError("ASPSP_DOWN")
    await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"], "initial_lookback_days": 180})
    # The PATCH still succeeds: the cron retries the backfill on its next run.
    assert res.status_code == 200
    body = body_of(res)
    assert body["success"] is True
    assert "initial_sync" not in body
    assert body["initial_sync_error"] == "ASPSP_DOWN"
    assert len(h.selection_receipts) == 1
    assert h.selection_receipts[0]["status"] == "active"

  async def test_clamps_initial_lookback_days_to_30_365(self, h: Harness) -> None:
    h.sync_result = sync_result()
    await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    # 9999 days -> clamped to 365.
    await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"], "initial_lookback_days": 9999})
    assert h.persist_calls[0]["p_initial_sync"]["lookback_days"] == 365

  async def test_saves_the_picked_window_with_the_activation_before_the_inline_import_runs_or_fails(self, h: Harness) -> None:
    h.sync_error = RuntimeError("ASPSP_DOWN")
    await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"], "initial_lookback_days": 180})
    assert res.status_code == 200
    # The cron's first sync reads this date when the inline import did not finish.
    expected_from = (datetime.now(UTC) - timedelta(days=180)).date().isoformat()
    assert h.selection_calls[0]["p_initial_sync"] == {"requested_from": expected_from, "lookback_days": 180}
    assert h.persist_calls == []

  async def test_saves_no_window_when_an_active_connection_only_changes_its_selection(self, h: Harness) -> None:
    await h.connection(status="active", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"], "initial_lookback_days": 180})
    assert res.status_code == 200
    assert h.selection_calls[0]["p_initial_sync"] is None

  async def test_surfaces_persistence_failure_after_a_successful_sync(self, h: Harness) -> None:
    # The sync ingests, but persisting initial_sync_completed_at fails: the client must see the failure (the cron
    # gates on initial_sync_completed_at IS NULL and self-heals).
    h.sync_result = sync_result(imported=12, returnedMinBookingDate="2026-03-01", returnedMaxBookingDate="2026-05-13")
    h.persist_error = CashAccountRpcError("connection lost", "XX000")
    await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"], "initial_lookback_days": 90})
    assert res.status_code == 200
    body = body_of(res)
    # No fake success: initial_sync must NOT be populated.
    assert "initial_sync" not in body
    assert "connection lost" in body["initial_sync_error"]
    assert h.selection_receipts[0]["status"] == "active"
    assert len(h.selection_receipts) == 1


class TestPerAccountLedgerMapping:
  async def test_keeps_an_enabled_account_without_a_mapping_on_its_ledger_when_another_account_of_the_save_is_moved(self, h: Harness) -> None:
    # The request a ledger-account suggestion sends (crm#1066): every account that syncs stays in enabled_uids, and only
    # the moved account carries a mapping. The others come out of the save exactly as they went in.
    await h.chart("1920")
    await h.connection(
      status="active",
      accounts_data=[
        {"uid": "acc-1", "currency": "SEK", "enabled": True, "ledger_account": "1940"},
        {"uid": "acc-2", "currency": "SEK", "enabled": True, "ledger_account": "1930"},
        {"uid": "acc-3", "currency": "SEK", "enabled": False, "ledger_account": "1931"},
      ],
    )
    await h.cash_row(external_uid="acc-1", connection="conn-1", ledger_account="1940")
    await h.cash_row(external_uid="acc-2", connection="conn-1", ledger_account="1930")
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1", "acc-2"], "account_mappings": [{"uid": "acc-1", "ledger_account": "1920"}]})
    assert res.status_code == 200
    submitted = [(a["uid"], a["enabled"], a["ledger_account"]) for a in h.selections()]
    assert submitted == [("acc-1", True, "1920"), ("acc-2", True, "1930"), ("acc-3", False, "1931")]
    assert [(a["uid"], a["enabled"], a["ledger_account"]) for a in h.selection_receipts[0]["accounts_data"]] == submitted
    # An active connection: the save starts no sync.
    assert h.sync_calls == []

  async def test_persists_ledger_account_from_account_mappings_into_accounts_data(self, h: Harness) -> None:
    h.sync_result = sync_result()
    await h.chart("1930", "1932", "1933")
    await h.connection(
      status="pending_selection",
      accounts_data=[
        {"uid": "acc-sek", "currency": "SEK", "enabled": True},
        {"uid": "acc-eur", "currency": "EUR", "enabled": True},
        {"uid": "acc-usd", "currency": "USD", "enabled": True},
      ],
    )
    res = await h.patch(
      {
        "connection_id": "conn-1",
        "enabled_uids": ["acc-sek", "acc-eur", "acc-usd"],
        "account_mappings": [
          {"uid": "acc-sek", "ledger_account": "1930"},
          {"uid": "acc-eur", "ledger_account": "1932"},
          {"uid": "acc-usd", "ledger_account": "1933"},
        ],
      }
    )
    assert res.status_code == 200
    written = h.written()
    assert [written[u]["ledger_account"] for u in ("acc-sek", "acc-eur", "acc-usd")] == ["1930", "1932", "1933"]

  async def test_rejects_ledger_account_not_in_bas_class_19(self, h: Harness) -> None:
    # Even though 3001 exists in the chart, routing the bank-side leg there would misroute every transaction.
    await h.chart("1930", "3001")
    await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"], "account_mappings": [{"uid": "acc-1", "ledger_account": "3001"}]})
    assert res.status_code == 400
    assert "klass 19" in body_of(res)["error"]

  async def test_rejects_ledger_account_that_is_malformed(self, h: Harness) -> None:
    await h.chart("1930")
    await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"], "account_mappings": [{"uid": "acc-1", "ledger_account": "19"}]})
    assert res.status_code == 400
    assert "klass 19" in body_of(res)["error"]

  async def test_rejects_ledger_account_that_does_not_exist_in_chart_of_accounts(self, h: Harness) -> None:
    await h.chart("1930")  # 1932 not in the chart
    await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-eur", "currency": "EUR", "enabled": True}])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-eur"], "account_mappings": [{"uid": "acc-eur", "ledger_account": "1932"}]})
    assert res.status_code == 400
    body = body_of(res)
    assert "finns inte i kontoplanen" in body["error"]
    assert body["invalid_accounts"] == ["1932"]

  async def test_preserves_existing_ledger_account_when_account_mappings_is_omitted(self, h: Harness) -> None:
    await h.chart("1930", "1932")
    await h.connection(
      status="active",
      accounts_data=[
        {"uid": "acc-1", "currency": "SEK", "enabled": True, "ledger_account": "1930"},
        {"uid": "acc-2", "currency": "EUR", "enabled": True, "ledger_account": "1932"},
      ],
    )
    # No account_mappings: a pure selection edit (disable acc-2).
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"]})
    assert res.status_code == 200
    written = h.written()
    # Both ledger_account values stay intact even though acc-2 is now disabled.
    assert (written["acc-1"]["ledger_account"], written["acc-2"]["ledger_account"]) == ("1930", "1932")

  async def test_re_allocates_ledger_account_when_an_account_mappings_entry_sets_it_to_null(self, h: Harness) -> None:
    # Explicit null means "reset to auto": the cleared account gets a fresh allocation.
    h.sync_result = sync_result()
    await h.chart("1930")
    await h.connection(status="active", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True, "ledger_account": "1930"}])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"], "account_mappings": [{"uid": "acc-1", "ledger_account": None}]})
    assert res.status_code == 200
    assert len(h.allocate_calls) == 1
    assert h.written()["acc-1"]["ledger_account"] == "1930"

  async def test_returns_400_when_two_accounts_map_to_the_same_ledger_account(self, h: Harness) -> None:
    await h.chart("1930")
    await h.connection(
      status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}, {"uid": "acc-2", "currency": "SEK", "enabled": True}]
    )
    res = await h.patch(
      {
        "connection_id": "conn-1",
        "enabled_uids": ["acc-1", "acc-2"],
        "account_mappings": [{"uid": "acc-1", "ledger_account": "1930"}, {"uid": "acc-2", "ledger_account": "1930"}],
      }
    )
    assert res.status_code == 400
    body = body_of(res)
    assert "samma konto" in body["error"]
    assert body["duplicate_accounts"] == ["1930"]
    # Nothing written: the collision is rejected before any save.
    assert h.selection_receipts == []
    assert h.selection_calls == []

  async def test_returns_400_naming_the_bank_account_when_a_mapping_targets_a_ledger_another_connection_syncs_onto(self, h: Harness) -> None:
    await h.chart("1935")
    await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    await h.connection("conn-OTHER", status="active", accounts_data=[], bank_name="Swedbank")
    await h.cash_row(external_uid="other-acc", connection="conn-OTHER", ledger_account="1935", iban="SE00 0000 0000 0000 0000 1234", name="Sparkonto")
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"], "account_mappings": [{"uid": "acc-1", "ledger_account": "1935"}]})
    assert res.status_code == 400
    body = body_of(res)
    assert body["error"] == (
      "Bokföringskonto 1935 används redan av bankkontot Sparkonto (Swedbank ••1234), ett annat bankkonto som hämtas via en annan bankkoppling. "
      + "Inget sparades. Välj ett annat bokföringskonto, eller ge först det kontot ett annat bokföringskonto: "
      + "Inställningar > Kopplingar > Bank, tre punkter vid den banken, Välj konton."
    )
    assert body["conflicting_accounts"] == ["1935"]
    assert h.selection_calls == []

  async def test_allows_a_mapping_onto_a_ledger_held_only_by_a_revoked_connection(self, h: Harness) -> None:
    # Issue #916: rows orphaned by a disconnect that predates the claim release still point at the revoked connection.
    h.sync_result = sync_result()
    h.revoked = {"conn-REVOKED"}
    await h.chart("1930")
    await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    await h.connection("conn-REVOKED", status="revoked", accounts_data=[])
    await h.cash_row(external_uid="old-acc", connection="conn-REVOKED", ledger_account="1930")
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"], "account_mappings": [{"uid": "acc-1", "ledger_account": "1930"}]})
    assert res.status_code == 200
    # The revoked-status lookup was scoped to the foreign connection ids.
    assert h.revoked_calls == [(str(h.company), [h.ids["conn-REVOKED"]])]
    # The mirror received the user's pick, not an overflow slot.
    assert any(s["uid"] == "acc-1" and s["ledger_account"] == "1930" for s in h.selections())

  async def test_allocates_distinct_ledgers_for_legacy_accounts_with_no_mapping_at_all(self, h: Harness) -> None:
    h.sync_result = sync_result()
    await h.connection(
      status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}, {"uid": "acc-2", "currency": "SEK", "enabled": True}]
    )
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1", "acc-2"]})
    assert res.status_code == 200
    written = h.written()
    assert (written["acc-1"]["ledger_account"], written["acc-2"]["ledger_account"]) == ("1930", "1931")
    # The save received the same distinct assignments.
    assert sorted(s["ledger_account"] for s in h.selections()) == ["1930", "1931"]

  async def test_preserves_the_mirrored_cash_accounts_ledger_for_accounts_without_a_stored_value(self, h: Harness) -> None:
    await h.chart("1940")
    await h.connection(status="active", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    await h.cash_row(external_uid="acc-1", connection="conn-1", ledger_account="1940")
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"]})
    assert res.status_code == 200
    # No allocation: the existing mirrored assignment wins.
    assert h.allocate_calls == []
    assert h.written()["acc-1"]["ledger_account"] == "1940"

  async def test_rejects_account_mappings_that_is_not_an_array(self, h: Harness) -> None:
    await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"], "account_mappings": "not-an-array"})
    assert res.status_code == 400
    assert "account_mappings" in body_of(res)["error"]

  async def test_rejects_account_mappings_with_uids_not_in_the_connection_accounts_data(self, h: Harness) -> None:
    # Without this, a typo'd UID is silently dropped while the response is still 200.
    await h.chart("1930", "1932")
    await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    res = await h.patch(
      {
        "connection_id": "conn-1",
        "enabled_uids": ["acc-1"],
        "account_mappings": [{"uid": "acc-1", "ledger_account": "1930"}, {"uid": "acc-typo", "ledger_account": "1932"}],
      }
    )
    assert res.status_code == 400
    body = body_of(res)
    assert "account_mappings" in body["error"]
    assert body["unknown_uids"] == ["acc-typo"]


class TestUncheckedAccountsSoftClaim:
  """The reported dead end (support case 2026-09-09): the wrong bank account had been synced onto 1930, the user
  unchecked it and put the right one on 1930, and the save answered 400 because the unchecked account still counted as
  a claim."""

  async def test_lets_a_checked_account_take_1930_from_an_unchecked_one_on_the_same_connection(self, h: Harness) -> None:
    h.sync_result = sync_result()
    await h.chart("1930")
    await h.connection(
      status="pending_selection",
      accounts_data=[
        {"uid": "acc-wrong", "currency": "SEK", "enabled": True, "ledger_account": "1930"},
        {"uid": "acc-right", "currency": "SEK", "enabled": True, "ledger_account": "1935"},
      ],
    )
    await h.cash_row(label="row-1930", external_uid="acc-wrong", connection="conn-1", ledger_account="1930")
    await h.cash_row(label="row-1935", external_uid="acc-right", connection="conn-1", ledger_account="1935")
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-right"], "account_mappings": [{"uid": "acc-right", "ledger_account": "1930"}]})
    assert res.status_code == 200
    # accounts_data: the unchecked account no longer pre-fills 1930, the checked one holds it.
    written = h.written()
    assert written["acc-wrong"]["enabled"] is False
    assert "ledger_account" not in written["acc-wrong"]
    assert written["acc-right"]["ledger_account"] == "1930"
    # Only the checked account carries a ledger; the yielded one has no row to write.
    assert len([s for s in h.selections() if s.get("ledger_account")]) == 1
    assert any(s["uid"] == "acc-right" and s["ledger_account"] == "1930" and s["enabled"] is True for s in h.selections())
    assert h.allocate_calls == []

  async def test_keeps_an_unchecked_account_on_its_ledger_when_nobody_claims_it_mirrored_as_disabled(self, h: Harness) -> None:
    await h.chart("1930", "1935")
    await h.connection(
      status="active",
      accounts_data=[
        {"uid": "acc-1", "currency": "SEK", "enabled": True, "ledger_account": "1930"},
        {"uid": "acc-2", "currency": "SEK", "enabled": True, "ledger_account": "1935"},
      ],
    )
    await h.cash_row(label="row-1930", external_uid="acc-1", connection="conn-1", ledger_account="1930")
    await h.cash_row(label="row-1935", external_uid="acc-2", connection="conn-1", ledger_account="1935")
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"]})
    assert res.status_code == 200
    written = h.written()
    assert (written["acc-2"]["enabled"], written["acc-2"]["ledger_account"]) == (False, "1935")
    # Re-checking later lands back on 1935: the row stays, its enabled flag flips off.
    assert len(h.selections()) == 2
    assert any(s["uid"] == "acc-2" and s["ledger_account"] == "1935" and s["enabled"] is False for s in h.selections())

  async def test_submits_both_requested_ledger_changes_in_one_checked_save(self, h: Harness) -> None:
    await h.chart("1930", "1935")
    await h.connection(
      status="active",
      accounts_data=[
        {"uid": "acc-1", "currency": "SEK", "enabled": True, "ledger_account": "1930"},
        {"uid": "acc-2", "currency": "SEK", "enabled": True, "ledger_account": "1935"},
      ],
    )
    await h.cash_row(label="row-1930", external_uid="acc-1", connection="conn-1", ledger_account="1930")
    await h.cash_row(label="row-1935", external_uid="acc-2", connection="conn-1", ledger_account="1935")
    res = await h.patch(
      {
        "connection_id": "conn-1",
        "enabled_uids": ["acc-1", "acc-2"],
        "account_mappings": [{"uid": "acc-1", "ledger_account": "1935"}, {"uid": "acc-2", "ledger_account": "1930"}],
      }
    )
    assert res.status_code == 200
    # Both assignments are submitted together; the database validates their physical identity.
    written = h.written()
    assert (written["acc-1"]["ledger_account"], written["acc-2"]["ledger_account"]) == ("1935", "1930")
    assert sorted((s["uid"], s["ledger_account"]) for s in h.selections()) == [("acc-1", "1935"), ("acc-2", "1930")]

  async def test_lets_a_mapping_take_a_ledger_held_by_an_account_that_is_unchecked_in_another_connection(self, h: Harness) -> None:
    h.sync_result = sync_result()
    await h.chart("1935")
    await h.connection(status="pending_selection", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    await h.cash_row(label="row-other", external_uid="other-acc", connection="conn-OTHER", ledger_account="1935", enabled=False)
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-1"], "account_mappings": [{"uid": "acc-1", "ledger_account": "1935"}]})
    # Contrast with the synced-elsewhere case, which stays a 400.
    assert res.status_code == 200
    assert any(s["uid"] == "acc-1" and s["ledger_account"] == "1935" for s in h.selections())

  async def test_returns_500_without_starting_sync_when_the_atomic_selection_fails(self, h: Harness) -> None:
    h.selection_error = CashAccountRpcError("boom", "XX000")
    await h.chart("1930")
    await h.connection(
      status="active",
      accounts_data=[
        {"uid": "acc-wrong", "currency": "SEK", "enabled": True, "ledger_account": "1930"},
        {"uid": "acc-right", "currency": "SEK", "enabled": True, "ledger_account": "1935"},
      ],
    )
    await h.cash_row(label="row-1930", external_uid="acc-wrong", connection="conn-1", ledger_account="1930")
    await h.cash_row(label="row-1935", external_uid="acc-right", connection="conn-1", ledger_account="1935")
    res = await h.patch({"connection_id": "conn-1", "enabled_uids": ["acc-right"], "account_mappings": [{"uid": "acc-right", "ledger_account": "1930"}]})
    assert res.status_code == 500
    assert h.selection_receipts == []
    assert len(h.selection_calls) == 1
    assert h.sync_calls == []


class TestMovingAnAccountOntoTheLedgerTheBooksUse:
  """crm#1021: the account was synced onto 1931 and moving it to 1930, where the imported history and the seeded manual
  1930 row are, answered the generic validation error."""

  MAIN = {"uid": "acc-main", "currency": "SEK", "iban": "SE00 0000 0000 0000 0000 0001", "name": "Företaget", "enabled": True, "ledger_account": "1931"}
  OTHER = {"uid": "acc-other", "currency": "SEK", "iban": "SE00 0000 0000 0000 0000 0002", "name": "Företaget", "enabled": True, "ledger_account": "1910"}

  async def _save(self, h: Harness) -> Any:
    await h.chart("1930", "1910")
    await h.connection(status="active", accounts_data=[self.MAIN, self.OTHER])
    await h.cash_row(label="cash-seeded", external_uid=None, connection=None, ledger_account="1930", iban=None, name="Företagskonto (SEK)")
    await h.cash_row(label="cash-main", external_uid="acc-main", connection="conn-1", ledger_account="1931", iban=self.MAIN["iban"])
    await h.cash_row(label="cash-other", external_uid="acc-other", connection="conn-1", ledger_account="1910", iban=self.OTHER["iban"])
    return await h.patch(
      {
        "connection_id": "conn-1",
        "enabled_uids": ["acc-main", "acc-other"],
        "account_mappings": [{"uid": "acc-main", "ledger_account": "1930"}, {"uid": "acc-other", "ledger_account": "1910"}],
      }
    )

  async def test_submits_the_move_the_seeded_manual_1930_row_is_no_claim_of_another_connection(self, h: Harness) -> None:
    res = await self._save(h)
    assert res.status_code == 200
    assert h.selections() == [
      {"uid": "acc-main", "enabled": True, "currency": "SEK", "ledger_account": "1930", "reuse_cash_account_id": None},
      {"uid": "acc-other", "enabled": True, "currency": "SEK", "ledger_account": "1910", "reuse_cash_account_id": h.ids["cash-other"]},
    ]
    assert h.sync_calls == []

  async def test_answers_a_refused_move_with_the_refusal_itself_naming_the_bank_account(self, h: Harness) -> None:
    detail = {
      "ledger_account": "1930",
      "dependencies": ["reconciliation-attachment"],
      "cash_account": {
        "id": "cash-main",
        "ledger_account": "1931",
        "name": "Företaget",
        "iban_last4": "0001",
        "bank_name": "Test bank",
        "connection_live": True,
      },
    }
    h.selection_error = CashAccountRpcError("CASH_ACCOUNT_RETIREMENT_HAS_DEPENDENCIES", "23514", json.dumps(detail))
    res = await self._save(h)
    assert res.status_code == 409
    error = body_of(res)["error"]
    assert error["code"] == "CASH_ACCOUNT_RETIREMENT_HAS_DEPENDENCIES"
    assert error["message"] == (
      "Bankkontot Företaget (Test bank ••0001) kan inte flyttas från 1931 till 1930 automatiskt, "
      + "eftersom kontot på 1931 har underlag bifogade till en avstämning. Inget sparades. "
      + "Behåll 1931, eller kontakta supporten så hjälper vi dig att flytta det."
    )
    assert h.emit.events == []

  async def test_still_answers_the_refusal_by_its_own_code_when_the_database_names_no_account(self, h: Harness) -> None:
    h.selection_error = CashAccountRpcError("CASH_ACCOUNT_RETIREMENT_HAS_DEPENDENCIES", "23514")
    res = await self._save(h)
    assert res.status_code == 409
    error = body_of(res)["error"]
    assert error["code"] == "CASH_ACCOUNT_RETIREMENT_HAS_DEPENDENCIES"
    assert "ogiltiga uppgifter" not in error["message"]
