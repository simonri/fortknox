"""Port of src/app/api/cash-accounts/[id]/__tests__/route.test.ts (24): PATCH /cash-accounts/{id} (verifikationsserie
per bankkonto, payee fields, the enabled toggle).

The TS asserted on a call-capturing Supabase mock (which UPDATE payload, which filters). Here the route runs against
the database: an UPDATE payload is the stored row, "no update" is the row unchanged, the role mock is the membership
row, and the race cases (a bank connection claiming the row between the read and the write) change the row inside
the service at the point the TS queued the second answer.
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
import structlog
from api.agent import service as agent_service
from api.cash_accounts import service as cash_service
from api.cash_accounts.manage import CashAccountOperationContext, update_cash_account
from api.models.user import User
from api.tests.banking.cash_world import hidden
from api.tests.banking.conftest import cash_account, insert_bank_connection, insert_cash_account, insert_transaction, refuse, set_role
from api.tests.ledger.conftest import anonymous, insert_entry, insert_period
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CA_1 = UUID("11111111-1111-4111-8111-111111111111")
CA_OTHER = UUID("22222222-2222-4222-8222-222222222222")


def patch(client: httpx.AsyncClient, body: Any, account_id: Any = CA_1) -> Any:
  return client.patch(f"/cash-accounts/{account_id}", json=body)


async def row(session: AsyncSession, account_id: UUID = CA_1) -> dict[str, Any]:
  found = await cash_account(session, account_id)
  assert found is not None
  return found


class TestPayeeAndSeries:
  async def test_payee_fields_403_for_a_member_no_role_lookup_for_a_pure_voucher_series_write(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_cash_account(session, company, id=CA_1)
    await set_role(session, company, user.id, "member")
    role_checks: list[Any] = []
    real = agent_service.require_company_admin

    async def counting(*args: Any) -> Any:
      role_checks.append(args)
      return await real(*args)

    monkeypatch.setattr(agent_service, "require_company_admin", counting)
    forbidden = await patch(client, {"bankgiro": "5050-1055"})
    assert forbidden.status_code == 403
    assert (await row(session))["bankgiro"] is None

    series = await patch(client, {"voucher_series": "M"})
    assert series.status_code == 200
    assert len(role_checks) == 1

  async def test_payee_fields_400_on_an_invalid_bankgiro_or_an_unknown_key(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await insert_cash_account(session, company, id=CA_1)
    before = await row(session)
    assert (await patch(client, {"bankgiro": "12"})).status_code == 400
    assert (await patch(client, {"ledger_account": "1931"})).status_code == 400
    assert await row(session) == before

  async def test_payee_fields_400_on_a_psp_clearing_account_1686(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await insert_cash_account(session, company, id=CA_1, ledger_account="1686")
    res = await patch(client, {"bankgiro": "5050-1055", "invoice_payee": True})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_PAYEE_ACCOUNT_INVALID"
    assert (await row(session))["bankgiro"] is None

  async def test_payee_fields_owner_writes_bankgiro_clears_plusgiro_and_flags_the_account_as_payee(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    await insert_cash_account(session, company, id=CA_1, ledger_account="1930", plusgiro="12345-6")
    res = await patch(client, {"bankgiro": "5050-1055", "plusgiro": "", "invoice_payee": True})
    assert res.status_code == 200
    assert res.json()["data"]["bankgiro"] == "5050-1055"
    stored = await row(session)
    assert (stored["bankgiro"], stored["plusgiro"], stored["invoice_payee"]) == ("5050-1055", None, True)

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, company: UUID) -> None:
    await insert_cash_account(session, company, id=CA_1)
    assert (await anonymous(app, "PATCH", f"/cash-accounts/{CA_1}", json={"voucher_series": "M"})).status_code == 401

  async def test_returns_403_when_the_caller_is_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_cash_account(session, company, id=CA_1)
    await set_role(session, company, user.id, "viewer")
    assert (await patch(client, {"voucher_series": "M"})).status_code == 403
    assert (await row(session))["voucher_series"] is None

  async def test_returns_400_on_a_malformed_series_must_be_one_uppercase_letter(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await insert_cash_account(session, company, id=CA_1)
    for bad in ["m", "AB", "", 7]:
      assert (await patch(client, {"voucher_series": bad})).status_code == 400
    assert (await row(session))["voucher_series"] is None

  async def test_returns_400_when_voucher_series_is_missing_entirely(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await patch(client, {})).status_code == 400

  async def test_returns_404_for_an_id_that_is_not_a_uuid_without_touching_the_database(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    await insert_cash_account(session, company, id=CA_1)
    res = await patch(client, {"voucher_series": "M"}, "not-a-uuid")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "CASH_ACCOUNT_NOT_FOUND"
    assert (await row(session))["voucher_series"] is None

  async def test_returns_404_when_the_account_does_not_belong_to_the_company(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    await insert_cash_account(session, other, id=CA_OTHER)
    res = await patch(client, {"voucher_series": "M"}, CA_OTHER)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "CASH_ACCOUNT_NOT_FOUND"
    assert (await row(session, CA_OTHER))["voucher_series"] is None

  async def test_sets_the_series_and_returns_the_updated_account(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await insert_cash_account(session, company, id=CA_1, ledger_account="1931")
    res = await patch(client, {"voucher_series": "M"})
    assert res.status_code == 200
    assert res.json()["data"]["voucher_series"] == "M"
    assert (await row(session))["voucher_series"] == "M"

  async def test_clears_the_override_with_null_so_the_account_follows_the_per_type_default_again(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    await insert_cash_account(session, company, id=CA_1, ledger_account="1931", voucher_series="M")
    res = await patch(client, {"voucher_series": None})
    assert res.status_code == 200
    assert res.json()["data"]["voucher_series"] is None
    assert (await row(session))["voucher_series"] is None

  async def test_maps_a_database_error_to_the_canonical_error_envelope(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await insert_cash_account(session, company, id=CA_1)
    async with refuse(session, "cash_accounts", "UPDATE", "boom", "42P01"):
      res = await patch(client, {"voucher_series": "M"})
    assert res.status_code >= 400
    assert res.json()["error"]


class TestEnabledToggle:
  """crm#59: let a company disable an unused manual bank account."""

  @pytest.mark.parametrize("enabled", [False, True])
  async def test_returns_403_for_a_member_without_reading_or_writing_the_account(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, enabled: bool, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_cash_account(session, company, id=CA_1, enabled=not enabled)
    await set_role(session, company, user.id, "member")
    reads: list[Any] = []
    monkeypatch.setattr(cash_service, "has_open_transactions", lambda *a: reads.append(a))
    res = await patch(client, {"enabled": enabled})
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "FORBIDDEN"
    assert reads == []
    assert (await row(session))["enabled"] is (not enabled)

  async def test_returns_404_for_an_id_that_is_not_one_of_the_companys_bank_accounts(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await patch(client, {"enabled": False})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "CASH_ACCOUNT_NOT_FOUND"

  async def test_blocks_disabling_the_primary_cash_account(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await insert_cash_account(session, company, id=CA_1, is_primary=True)
    res = await patch(client, {"enabled": False})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "CASH_ACCOUNT_DISABLE_PRIMARY"
    assert (await row(session))["enabled"] is True

  async def test_blocks_disabling_an_account_with_an_open_unbooked_non_ignored_transaction(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_cash_account(session, company, id=CA_1)
    await insert_transaction(session, company, user.id, cash_account_id=CA_1)
    res = await patch(client, {"enabled": False})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "CASH_ACCOUNT_DISABLE_UNRESOLVED"
    assert (await row(session))["enabled"] is True

  async def test_does_not_treat_a_junction_anchored_split_transaction_as_open_work(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_cash_account(session, company, id=CA_1, ledger_account="1931")
    tx = await insert_transaction(session, company, user.id, cash_account_id=CA_1, amount=100)
    period = await insert_period(session, company, user.id)
    entry, _ = await insert_entry(session, company, user.id, period, [("1931", 100, 0), ("3001", 0, 100)])
    await _link(session, company, tx, entry)
    res = await patch(client, {"enabled": False})
    assert res.status_code == 200

  async def test_finds_an_open_transaction_beyond_the_old_50_row_cap(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_cash_account(session, company, id=CA_1, ledger_account="1931")
    period = await insert_period(session, company, user.id)
    entry, _ = await insert_entry(session, company, user.id, period, [("1931", 5900, 0), ("3001", 0, 5900)])
    txs = [await insert_transaction(session, company, user.id, cash_account_id=CA_1, amount=100) for _ in range(60)]
    ordered = sorted(txs, key=str)
    for tx in ordered[:59]:  # the last one in id order stays open
      await _link(session, company, tx, entry)
    res = await patch(client, {"enabled": False})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "CASH_ACCOUNT_DISABLE_UNRESOLVED"

  async def test_refuses_the_disable_when_the_open_row_count_fails(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    """A guard that did not run lets nothing through."""
    await insert_cash_account(session, company, id=CA_1)
    async with hidden(session, "open_bank_rows"):
      assert (await patch(client, {"enabled": False})).status_code >= 400
    assert (await row(session))["enabled"] is True

  async def test_disables_a_manual_non_primary_account_with_no_open_transactions(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await insert_cash_account(session, company, id=CA_1)
    res = await patch(client, {"enabled": False})
    assert res.status_code == 200
    assert res.json()["data"]["enabled"] is False
    assert (await row(session))["enabled"] is False

  async def test_re_enabling_an_account_skips_the_primary_and_open_work_guards(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_cash_account(session, company, id=CA_1, is_primary=True, enabled=False)
    reads: list[Any] = []
    monkeypatch.setattr(cash_service, "has_open_transactions", lambda *a: reads.append(a))
    res = await patch(client, {"enabled": True})
    assert res.status_code == 200
    assert res.json()["data"]["enabled"] is True
    assert reads == []

  @pytest.mark.parametrize("enabled", [False, True])
  async def test_answers_409_for_an_account_a_bank_connection_holds_without_writing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, enabled: bool
  ) -> None:
    connection = await insert_bank_connection(session, company, user.id)
    await insert_cash_account(session, company, id=CA_1, bank_connection_id=connection, source="enable_banking", enabled=not enabled)
    res = await patch(client, {"enabled": enabled})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "CASH_ACCOUNT_ENABLED_BANK_MANAGED"
    assert (await row(session))["enabled"] is (not enabled)

  async def test_carries_the_connection_and_primary_rules_in_the_update_itself(self, session: AsyncSession, company: UUID, user: User) -> None:
    connection = await insert_bank_connection(session, company, user.id)
    held = await insert_cash_account(session, company, ledger_account="1931", bank_connection_id=connection, source="enable_banking")
    primary = await insert_cash_account(session, company, ledger_account="1930", is_primary=True)
    # Called directly, past the route's refusal read: the UPDATE alone refuses both.
    assert await cash_service.set_enabled(session, company, held, False) is None
    assert await cash_service.set_enabled(session, company, primary, False) is None
    assert (await row(session, held))["enabled"] is True
    assert (await row(session, primary))["enabled"] is True

  async def test_answers_409_not_404_when_a_bank_connection_claims_the_row_between_the_read_and_the_write(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_cash_account(session, company, id=CA_1)
    connection = await insert_bank_connection(session, company, user.id)
    real = cash_service.has_open_transactions

    async def claim_then_answer(s: AsyncSession, *args: Any) -> bool:
      answer = await real(s, *args)
      await s.execute(text("UPDATE cash_accounts SET bank_connection_id = :b WHERE id = :id"), {"b": connection, "id": CA_1})
      return answer

    monkeypatch.setattr(cash_service, "has_open_transactions", claim_then_answer)
    res = await patch(client, {"enabled": False})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "CASH_ACCOUNT_ENABLED_BANK_MANAGED"
    assert (await row(session))["enabled"] is True


IBAN = "SE3550000000054910000003"
OTHER_IBAN = "SE4550000000058398257466"


class TestTypedBankIdentity:
  """crm#1270: a disabled account typed in by hand takes its bank identity (iban) along with its printed IBAN."""

  async def _duplicate(self, session: AsyncSession, company: UUID, **columns: Any) -> None:
    await insert_cash_account(session, company, **{"id": CA_1, "ledger_account": "1938", "enabled": False, "iban": IBAN, "payee_iban": IBAN, **columns})

  async def _identity(self, session: AsyncSession) -> tuple[str | None, str | None]:
    found = await row(session)
    return found["iban"], found["payee_iban"]

  async def test_clearing_the_iban_of_a_disabled_account_lets_go_of_the_identity(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await self._duplicate(session, company)
    res = await patch(client, {"iban": ""})
    assert res.status_code == 200
    assert (res.json()["data"]["iban"], res.json()["data"]["payee_iban"]) == (None, None)
    assert await self._identity(session) == (None, None)
    # The real account can now carry it.
    created = await client.post("/cash-accounts", json={"name": "Rätt konto", "currency": "SEK", "payee": {"iban": IBAN}})
    assert created.status_code == 201

  async def test_changing_it_moves_the_identity_along(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await self._duplicate(session, company)
    assert (await patch(client, {"iban": OTHER_IBAN})).status_code == 200
    assert await self._identity(session) == (OTHER_IBAN, OTHER_IBAN)

  async def test_turning_the_account_off_in_the_same_request_counts(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await self._duplicate(session, company, enabled=True)
    assert (await patch(client, {"iban": None, "enabled": False})).status_code == 200
    assert await self._identity(session) == (None, None)

  @pytest.mark.parametrize("columns", [{"enabled": True}, {"source": "enable_banking"}], ids=["an account in use", "a row a bank held"])
  async def test_keeps_the_identity_of(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, columns: dict[str, Any]) -> None:
    await self._duplicate(session, company, **columns)
    assert (await patch(client, {"iban": None})).status_code == 200
    assert await self._identity(session) == (IBAN, None)

  async def test_keeps_an_identity_another_row_shares(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    connection = await insert_bank_connection(session, company, user.id)
    await insert_cash_account(session, company, iban=IBAN, bank_connection_id=connection, source="enable_banking")
    await self._duplicate(session, company)
    assert (await patch(client, {"iban": None})).status_code == 200
    assert await self._identity(session) == (IBAN, None)

  async def test_a_disabled_row_still_counts_as_the_other_account(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await self._duplicate(session, company)
    other = await insert_cash_account(session, company)
    res = await patch(client, {"iban": IBAN}, other)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "CASH_ACCOUNT_IBAN_DUPLICATE"

  async def test_a_dry_run_names_the_move_and_writes_nothing(self, session: AsyncSession, company: UUID, user: User) -> None:
    await self._duplicate(session, company)
    ctx = CashAccountOperationContext(session=session, company_id=company, user_id=user.id, log=structlog.get_logger("test"))
    outcome = await update_cash_account(ctx, str(CA_1), {"iban": ""}, dry_run=True)
    assert outcome.preview == {"cash_account_id": str(CA_1), "changes": {"iban": None, "bank_identity_iban": None}}
    assert await self._identity(session) == (IBAN, IBAN)


async def _link(session: AsyncSession, company: UUID, tx: UUID, entry: UUID) -> None:
  user_id = (await session.execute(text("SELECT user_id FROM transactions WHERE id = :t"), {"t": tx})).scalar_one()
  await session.execute(
    text("INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount) VALUES (:u, :c, :t, :e, 100)"),
    {"u": user_id, "c": company, "t": tx, "e": entry},
  )
