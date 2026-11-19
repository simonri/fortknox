"""End-to-end case for GET /extensions/enable-banking/callback with only the provider faked (no TS counterpart: the
TS route test mocks every helper, so it never runs the configuration RPCs).

The ported read_bank_callback_configuration, bank_configuration_token, finalize_bank_callback,
supersede_bank_connections, promote_psd2_cash_account, resolve_psd2_ledger_account and the cross-company lookup run
against the database; Enable Banking's POST/DELETE /sessions and import_export's buildSIEAccountRows (a stub) are
faked.
"""

import json
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.accounts.account_classifier import classify_account
from api.accounts.bas_reference import get_bas_reference
from api.mcp import service as connect
from api.models.user import User
from api.open_banking import api_client
from api.settings import settings
from api.sie import service as sie_service
from api.tests.ledger.owner_fakes import fake_if_stubbed
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

IBAN_A = "SE4550000000058398257466"
IBAN_B = "SE7280000810340009783242"


# src/lib/import/account-sync.ts buildSIEAccountRows / buildInsertRow, for bank ledgers (no VAT defaults).
def build_sie_account_rows(company_id: Any, user_id: Any, mappings: list[dict[str, Any]]) -> list[dict[str, Any]]:
  by_number = {m["targetAccount"]: m for m in mappings if m.get("targetAccount")}
  rows = []
  for number, mapping in by_number.items():
    ref = get_bas_reference(number)
    name = (ref["account_name"] if ref else None) or mapping.get("targetName") or mapping.get("sourceName") or f"Konto {number}"
    classified = classify_account(number)
    rows.append(
      {
        "user_id": str(user_id),
        "company_id": str(company_id),
        "account_number": number,
        "account_name": name,
        "account_class": ref["account_class"] if ref else int(number[0]),
        "account_group": ref["account_group"] if ref else number[:2],
        "account_type": ref["account_type"] if ref else classified["account_type"],
        "normal_balance": ref["normal_balance"] if ref else classified["normal_balance"],
        "sru_code": None,
        "k2_excluded": ref.get("k2_excluded", False) if ref else False,
        "plan_type": "full_bas",
        "is_active": True,
        "is_system_account": False,
        "description": ref.get("description") if ref else name,
        "sort_order": int(number),
      }
    )
  return rows


async def _insert_connection(session: AsyncSession, **values: Any) -> str:
  params = {**values, "accounts_data": json.dumps(values.get("accounts_data")) if values.get("accounts_data") is not None else None}
  cols = ", ".join(params)
  binds = ", ".join(f"CAST(:{k} AS jsonb)" if k == "accounts_data" else f":{k}" for k in params)
  return str((await session.execute(text(f"INSERT INTO bank_connections ({cols}) VALUES ({binds}) RETURNING id"), params)).scalar_one())


async def test_a_reconnect_supersedes_the_old_row_reuses_its_ledger_and_mirrors_every_account(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  deleted: list[str] = []

  async def create_session(code: str, connector_state: str | None = None) -> dict[str, Any]:
    return {
      "session_id": "new-session",
      "access": {"valid_until": "2027-12-31T00:00:00Z"},
      "accounts": [
        {"uid": "a", "currency": "SEK", "account_id": {"iban": IBAN_A}, "name": "Företagskonto"},
        {"uid": "b", "currency": "SEK", "account_id": {"iban": IBAN_B}, "name": "Sparkonto"},
      ],
    }

  async def delete_session(session_id: str) -> None:
    deleted.append(session_id)

  monkeypatch.setattr(api_client, "create_session", create_session)
  monkeypatch.setattr(api_client, "delete_session", delete_session)
  monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "http://localhost:3000")
  fake_if_stubbed(monkeypatch, sie_service, "build_sie_account_rows", build_sie_account_rows)
  fake_if_stubbed(monkeypatch, connect, "is_connector_state", lambda s: isinstance(s, str) and s.startswith("ck1."))

  c, u = str(company), str(user.id)
  old = await _insert_connection(
    session,
    user_id=u,
    company_id=c,
    bank_name="TestBank",
    status="expired",
    session_id="donor-session",
    accounts_data=[{"uid": "old", "currency": "SEK", "iban": IBAN_A, "enabled": True, "dedup_scope": "legacy-scope"}],
  )
  await session.execute(text("DELETE FROM cash_accounts WHERE company_id = :c"), {"c": c})
  kept_cash = str(
    (
      await session.execute(
        text("""INSERT INTO cash_accounts (company_id, bank_connection_id, external_uid, currency, ledger_account, iban, source)
                VALUES (:c, :b, 'old', 'SEK', '1930', :iban, 'enable_banking') RETURNING id"""),
        {"c": c, "b": old, "iban": IBAN_A},
      )
    ).scalar_one()
  )
  new = await _insert_connection(session, user_id=u, company_id=c, bank_name="TestBank", status="pending", oauth_state="valid-state")

  res = await client.get("/extensions/enable-banking/callback", params={"code": "auth-code", "state": "valid-state"})
  assert res.status_code == 200
  assert f"/settings/banking?select_accounts={new}" in res.text

  row = (await session.execute(text("SELECT * FROM bank_connections WHERE id = :id"), {"id": new})).mappings().one()
  assert (row["status"], row["session_id"], row["oauth_state"]) == ("pending_selection", "new-session", None)
  accounts = {a["uid"]: a for a in row["accounts_data"]}
  assert (accounts["a"]["dedup_scope"], accounts["a"]["ledger_account"], accounts["a"]["enabled"]) == ("legacy-scope", "1930", True)
  assert (accounts["b"]["dedup_scope"], accounts["b"]["ledger_account"], accounts["b"]["enabled"]) == (IBAN_B, "1931", True)

  superseded = (await session.execute(text("SELECT status, superseded_by, session_id FROM bank_connections WHERE id = :id"), {"id": old})).mappings().one()
  assert (superseded["status"], str(superseded["superseded_by"]), superseded["session_id"]) == ("revoked", new, None)

  cash = {r["ledger_account"]: r for r in (await session.execute(text("SELECT * FROM cash_accounts WHERE company_id = :c"), {"c": c})).mappings().all()}
  assert set(cash) == {"1930", "1931"}
  assert (str(cash["1930"]["id"]), str(cash["1930"]["bank_connection_id"]), cash["1930"]["external_uid"]) == (kept_cash, new, "a")
  assert (str(cash["1931"]["bank_connection_id"]), cash["1931"]["external_uid"], cash["1931"]["iban"]) == (new, "b", IBAN_B)
  chart = {r[0] for r in (await session.execute(text("SELECT account_number FROM chart_of_accounts WHERE company_id = :c"), {"c": c})).all()}
  assert {"1930", "1931"} <= chart
  # The superseded consent nobody holds any more is revoked at the provider.
  assert deleted == ["donor-session"]
