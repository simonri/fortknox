"""Port of src/app/api/bookkeeping/accounts/__tests__/accounts.test.ts (42): /bookkeeping/accounts (list/create),
/{number} (update/delete), /activate and /deactivate.

The TS asserted on a call-capturing Supabase mock (which table, which filters, the insert/update payload). Here the
routes run against the migrated database, so the same scenarios assert on the rows: the payload a create or update
wrote is the stored row, a refused write is a row left as it was, and the company scope is another company's row
staying out of the answer. The list route's PostgREST fallback (PGRST202: the RPC not deployed) has no Fortknox
counterpart, the query always exists; its case keeps what the fallback had to guarantee, the company's chart in
account_number order.
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.accounts import endpoints as account_endpoints
from api.models.user import User
from api.tests.ledger.conftest import account_row, anonymous, insert_account, insert_entry, insert_period
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LOKALHYRA = {"account_number": "5010", "account_name": "Lokalhyra", "account_type": "expense", "normal_balance": "debit"}


async def count_accounts(session: AsyncSession, company_id: UUID) -> int:
  return (await session.execute(text("SELECT count(*) FROM chart_of_accounts WHERE company_id = :c"), {"c": company_id})).scalar_one()


class TestListAccounts:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/bookkeeping/accounts")).status_code == 401

  async def test_returns_400_for_a_non_numeric_class_filter(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get("/bookkeeping/accounts", params={"class": "abc"})).status_code == 400

  async def test_lists_accounts_via_the_single_round_trip_query(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "1930", account_name="Företagskonto")
    await insert_account(session, company, user.id, "3001", is_active=False)
    res = await client.get("/bookkeeping/accounts")
    assert res.status_code == 200
    data = res.json()["data"]
    # Active only by default.
    assert [(a["account_number"], a["account_name"]) for a in data] == [("1930", "Företagskonto")]

  async def test_maps_class_3_and_active_false_onto_the_query(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "1930")
    await insert_account(session, company, user.id, "3001", is_active=False)
    await insert_account(session, company, user.id, "3740")
    res = await client.get("/bookkeeping/accounts", params={"class": "3", "active": "false"})
    assert res.status_code == 200
    assert [a["account_number"] for a in res.json()["data"]] == ["3001", "3740"]

  async def test_lists_the_company_chart_in_account_number_order(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    # The TS fell back to a paged fetch here (PGRST202); what that fallback guaranteed: company-scoped, ordered by
    # account_number (never sort_order, 0 on every seeded account).
    await insert_account(session, company, user.id, "3001")
    await insert_account(session, company, user.id, "1930")
    await session.execute(text("UPDATE chart_of_accounts SET sort_order = 0 WHERE company_id = :c"), {"c": company})
    other = await make_company(session, user, name="Other AB", active=False)
    await insert_account(session, other, user.id, "2440")
    res = await client.get("/bookkeeping/accounts")
    assert res.status_code == 200
    assert [a["account_number"] for a in res.json()["data"]] == ["1930", "3001"]

  async def test_returns_the_legacy_500_error_string_on_a_query_error(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(*args: Any) -> list[Any]:
      raise DBAPIError("SELECT", {}, Exception("boom"))

    monkeypatch.setattr(account_endpoints, "list_company_accounts", boom)
    res = await client.get("/bookkeeping/accounts")
    assert res.status_code == 500
    assert isinstance(res.json()["error"], str)


class TestCreateAccount:
  async def test_returns_409_with_a_swedish_message_on_duplicate_account_number(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "5010")
    res = await client.post("/bookkeeping/accounts", json=LOKALHYRA)
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "ACCOUNT_EXISTS"
    assert "5010" in error["message"]

  async def test_keeps_the_plain_409_when_the_colliding_account_is_active(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "5010", is_active=True)
    res = await client.post("/bookkeeping/accounts", json=LOKALHYRA)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "ACCOUNT_EXISTS"

  async def test_returns_account_exists_inactive_when_the_colliding_account_is_deactivated(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "3910", is_active=False)
    # The same number under another company, active: the lookup must be company-scoped.
    other = await make_company(session, user, name="Other AB", active=False)
    await insert_account(session, other, user.id, "3910", is_active=True)
    res = await client.post(
      "/bookkeeping/accounts",
      json={"account_number": "3910", "account_name": "Hyresintäkter egen", "account_type": "revenue", "normal_balance": "credit"},
    )
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "ACCOUNT_EXISTS_INACTIVE"
    assert "3910" in error["message"]
    assert error["details"]["account_number"] == "3910"

  async def test_forwards_default_vat_rate_into_the_insert(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post(
      "/bookkeeping/accounts",
      json={
        "account_number": "3740",
        "account_name": "Öres- och kronutjämning",
        "account_type": "revenue",
        "normal_balance": "debit",
        "default_vat_rate": 0,
      },
    )
    assert res.status_code == 200
    row = await account_row(session, company, "3740")
    assert row["default_vat_rate"] == 0

  async def test_forwards_default_vat_treatment_into_the_insert(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post(
      "/bookkeeping/accounts",
      json={**LOKALHYRA, "account_number": "4056", "account_name": "Inköp varor EU", "default_vat_treatment": "reverse_charge_eu_goods"},
    )
    assert res.status_code == 200
    assert (await account_row(session, company, "4056"))["default_vat_treatment"] == "reverse_charge_eu_goods"

  async def test_derives_the_booking_rate_when_a_treatment_is_set_without_one(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post(
      "/bookkeeping/accounts",
      json={**LOKALHYRA, "account_number": "4056", "account_name": "Inköp varor EU", "default_vat_treatment": "reverse_charge_eu_goods"},
    )
    assert res.status_code == 200
    assert float((await account_row(session, company, "4056"))["default_vat_rate"]) == 0.25

  async def test_creates_a_21xx_account_as_untaxed_reserves(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    # The Kontoplan dialog derives untaxed_reserves for every 21xx number (#2514).
    res = await client.post(
      "/bookkeeping/accounts",
      json={"account_number": "2129", "account_name": "Periodiseringsfond 2029", "account_type": "untaxed_reserves", "normal_balance": "credit"},
    )
    assert res.status_code == 200
    row = await account_row(session, company, "2129")
    assert (row["account_type"], row["account_class"]) == ("untaxed_reserves", 2)

  async def test_refuses_an_account_type_that_contradicts_the_account_class_without_inserting(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    res = await client.post(
      "/bookkeeping/accounts", json={"account_number": "2999", "account_name": "Fel typ", "account_type": "expense", "normal_balance": "debit"}
    )
    assert res.status_code == 400
    error = res.json()["error"]
    assert error["code"] == "ACCOUNT_TYPE_CLASS_CONFLICT"
    assert "Kontotypen" in error["message"]
    assert await count_accounts(session, company) == 0

  async def test_refuses_untaxed_reserves_outside_class_2(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post(
      "/bookkeeping/accounts",
      json={"account_number": "5999", "account_name": "Fel typ", "account_type": "untaxed_reserves", "normal_balance": "credit"},
    )
    assert res.status_code == 400
    assert await count_accounts(session, company) == 0

  async def test_rejects_a_treatment_that_cannot_apply_to_the_account_class(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post(
      "/bookkeeping/accounts",
      json={**LOKALHYRA, "account_number": "4056", "account_name": "Inköp varor EU", "default_vat_treatment": "standard_25"},
    )
    assert res.status_code == 400


class TestDeleteAccount:
  async def test_scopes_the_usage_check_to_the_company(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "5010")
    period = await insert_period(session, company, user.id)
    await insert_entry(session, company, user.id, period, [("4010", 7, 0), ("1930", 0, 7)])
    # Another company's use of the same BAS number never counts here.
    other = await make_company(session, user, name="Other AB", active=False)
    other_period = await insert_period(session, other, user.id)
    await insert_entry(session, other, user.id, other_period, [("5010", 7, 0), ("1930", 0, 7)])

    res = await client.delete("/bookkeeping/accounts/5010")
    assert res.status_code == 200
    assert res.json() == {"success": True}
    assert await account_row(session, company, "5010") is None

  async def test_refuses_deleting_an_account_used_in_this_company_with_409_account_in_use(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "5010")
    period = await insert_period(session, company, user.id)
    await insert_entry(session, company, user.id, period, [("5010", 3, 0), ("1930", 0, 3)])
    res = await client.delete("/bookkeeping/accounts/5010")
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "ACCOUNT_IN_USE"
    assert "Inaktivera" in error["message"]

  async def test_refuses_deleting_an_account_a_budget_uses_though_no_verifikat_does(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # accounted#134: the budget's amounts would go with the account (ON DELETE CASCADE).
    await insert_account(session, company, user.id, "5010")
    period = await insert_period(session, company, user.id)
    budget = (
      await session.execute(
        text("INSERT INTO budgets (company_id, user_id, fiscal_period_id, name) VALUES (:c, :u, :fp, 'Budget 2026') RETURNING id"),
        {"c": company, "u": user.id, "fp": period},
      )
    ).scalar_one()
    await session.execute(
      text("INSERT INTO budget_lines (budget_id, company_id, account_number, month, amount) VALUES (:b, :c, '5010', '2026-02-01', 200)"),
      {"b": budget, "c": company},
    )

    res = await client.delete("/bookkeeping/accounts/5010")

    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "ACCOUNT_IN_USE"
    assert error["message"] == ("Konto 5010 har belopp i en budget och kan inte tas bort. Ta bort beloppen ur budgeten först, eller inaktivera kontot.")
    assert error["details"] == {"account_number": "5010", "usage_count": 0, "budget_id": str(budget)}
    assert await account_row(session, company, "5010") is not None

  async def test_refuses_deleting_a_system_account(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "5010", is_system_account=True)
    res = await client.delete("/bookkeeping/accounts/5010")
    assert res.status_code == 400
    assert await account_row(session, company, "5010") is not None


class TestUpdateAccount:
  async def test_returns_400_when_the_body_has_nothing_to_update(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "5010")
    assert (await client.put("/bookkeeping/accounts/5010", json={})).status_code == 400

  async def test_maps_zero_rows_to_404(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.put("/bookkeeping/accounts/5010", json={"account_name": "Nytt namn"})
    assert res.status_code == 404
    error = res.json()["error"]
    assert error["code"] == "ACCOUNT_NOT_FOUND"
    assert error["message"] == "Kontot hittades inte."

  async def test_updates_the_account(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "5010")
    res = await client.put("/bookkeeping/accounts/5010", json={"account_name": "Nytt namn"})
    assert res.status_code == 200
    assert res.json()["data"]["account_name"] == "Nytt namn"

  async def test_forwards_vat_box_into_the_update_on_a_26xx_account(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "2617")
    res = await client.put("/bookkeeping/accounts/2617", json={"vat_box": "30"})
    assert res.status_code == 200
    assert (await account_row(session, company, "2617"))["vat_box"] == "30"

  async def test_refuses_vat_box_on_an_account_that_is_not_a_26xx_vat_account(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "4545")
    res = await client.put("/bookkeeping/accounts/4545", json={"vat_box": "60"})
    assert res.status_code == 400
    error = res.json()["error"]
    assert error["code"] == "ACCOUNT_VAT_BOX_NOT_VAT_ACCOUNT"
    assert "26xx" in error["message"]
    assert (await account_row(session, company, "4545"))["vat_box"] is None

  async def test_refuses_a_vat_box_value_outside_the_set(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "2617")
    assert (await client.put("/bookkeeping/accounts/2617", json={"vat_box": "49"})).status_code == 400

  async def test_forwards_default_vat_rate_into_the_update(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "3740", default_vat_rate=0.25)
    res = await client.put("/bookkeeping/accounts/3740", json={"default_vat_rate": 0})
    assert res.status_code == 200
    assert (await account_row(session, company, "3740"))["default_vat_rate"] == 0

  async def test_preserves_an_existing_booking_rate_when_updating_only_the_treatment(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "3041", default_vat_rate=0.12)
    res = await client.put("/bookkeeping/accounts/3041", json={"default_vat_treatment": "standard_25"})
    assert res.status_code == 200
    row = await account_row(session, company, "3041")
    assert row["default_vat_treatment"] == "standard_25"
    assert float(row["default_vat_rate"]) == 0.12

  async def test_derives_the_booking_rate_when_treatment_is_updated_and_the_stored_rate_is_unset(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "4056")
    res = await client.put("/bookkeeping/accounts/4056", json={"default_vat_treatment": "reverse_charge_eu_goods"})
    assert res.status_code == 200
    assert float((await account_row(session, company, "4056"))["default_vat_rate"]) == 0.25

  async def test_writes_only_the_field_the_caller_named(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "3010", default_vat_rate=0.25, default_vat_treatment="standard_25")
    await session.execute(text("UPDATE chart_of_accounts SET sru_code = '7410', description = 'Försäljning' WHERE company_id = :c"), {"c": company})
    before = dict(await account_row(session, company, "3010"))
    res = await client.put("/bookkeeping/accounts/3010", json={"account_name": "Nytt namn"})
    assert res.status_code == 200
    after = dict(await account_row(session, company, "3010"))
    changed = {k for k in before if before[k] != after[k] and k != "updated_at"}
    assert changed == {"account_name"}

  async def test_keeps_an_explicit_null_so_sru_code_can_be_cleared(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "5010")
    await session.execute(text("UPDATE chart_of_accounts SET sru_code = '7513' WHERE company_id = :c"), {"c": company})
    before = dict(await account_row(session, company, "5010"))
    res = await client.put("/bookkeeping/accounts/5010", json={"sru_code": None})
    assert res.status_code == 200
    after = dict(await account_row(session, company, "5010"))
    assert after["sru_code"] is None
    assert {k for k in before if before[k] != after[k] and k != "updated_at"} == {"sru_code"}

  async def test_drops_unknown_keys_instead_of_forwarding_them_to_the_update(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "5010")
    before = dict(await account_row(session, company, "5010"))
    res = await client.put("/bookkeeping/accounts/5010", json={"account_name": "Nytt namn", "is_system_account": True, "company_id": "other"})
    assert res.status_code == 200
    after = dict(await account_row(session, company, "5010"))
    assert {k for k in before if before[k] != after[k] and k != "updated_at"} == {"account_name"}


class TestActivateAccounts:
  async def test_returns_400_not_a_crash_on_invalid_json(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/bookkeeping/accounts/activate", content=b"{not json", headers={"Content-Type": "application/json"})
    assert res.status_code == 400
    assert res.json()["error"] == "account_numbers array required"

  async def test_returns_400_when_account_numbers_is_missing_or_empty(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post("/bookkeeping/accounts/activate", json={"account_numbers": []})).status_code == 400

  async def test_activates_a_known_bas_account_and_buckets_unknown_numbers(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post("/bookkeeping/accounts/activate", json={"account_numbers": ["1930", "0000"]})
    assert res.status_code == 200
    body = res.json()
    assert body["activated"] == 1
    assert body["unknown"] == ["0000"]
    assert body["data"] == [{"account_number": "1930"}]
    row = await account_row(session, company, "1930")
    assert (row["is_active"], row["plan_type"]) == (True, "full_bas")

  async def test_reactivates_an_existing_inactive_account_instead_of_inserting_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "3910", is_active=False)
    res = await client.post("/bookkeeping/accounts/activate", json={"account_numbers": ["3910"]})
    assert res.status_code == 200
    body = res.json()
    assert (body["reactivated"], body["activated"], body["unknown"]) == (1, 0, [])
    assert (await account_row(session, company, "3910"))["is_active"] is True
    assert await count_accounts(session, company) == 1

  async def test_skips_an_account_that_is_already_active(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "1930", account_name="Eget namn")
    res = await client.post("/bookkeeping/accounts/activate", json={"account_numbers": ["1930"]})
    assert res.status_code == 200
    body = res.json()
    assert (body["skipped"], body["reactivated"], body["activated"]) == (1, 0, 0)
    assert (await account_row(session, company, "1930"))["account_name"] == "Eget namn"


class TestDeactivateAccounts:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "POST", "/bookkeeping/accounts/deactivate", json={"account_numbers": ["4010"]})
    assert res.status_code == 401

  async def test_returns_400_when_account_numbers_is_missing_or_empty(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/bookkeeping/accounts/deactivate", json={"account_numbers": []})
    assert res.status_code == 400
    assert res.json()["error"] == "account_numbers array required"

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company = await make_company(session, user, role="viewer")
    await insert_account(session, company, user.id, "4010")
    res = await client.post("/bookkeeping/accounts/deactivate", json={"account_numbers": ["4010"]})
    assert res.status_code == 403
    assert (await account_row(session, company, "4010"))["is_active"] is True

  async def test_deactivates_the_never_used_accounts_and_reports_what_it_skipped(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "4010")
    await insert_account(session, company, user.id, "4020")
    await insert_account(session, company, user.id, "5010")
    await insert_account(session, company, user.id, "1930", is_system_account=True)
    await insert_account(session, company, user.id, "6110", is_active=False)
    period = await insert_period(session, company, user.id)
    await insert_entry(session, company, user.id, period, [("5010", 12, 0), ("2440", 0, 12)])
    # Another company's use of 4010 does not make it used here.
    other = await make_company(session, user, name="Other AB", active=False)
    other_period = await insert_period(session, other, user.id)
    await insert_entry(session, other, user.id, other_period, [("4010", 1, 0), ("1930", 0, 1)])

    res = await client.post("/bookkeeping/accounts/deactivate", json={"account_numbers": ["4010", "4020", "5010", "1930", "6110", "9999"]})
    assert res.status_code == 200
    body = res.json()
    assert body["deactivated"] == 2
    assert body["skipped_used"] == ["5010"]
    assert body["skipped_system"] == ["1930"]
    assert body["skipped_inactive"] == 1
    assert body["unknown"] == ["9999"]
    assert sorted(a["account_number"] for a in body["data"]) == ["4010", "4020"]
    # Exactly the unused set flipped.
    states = {n: (await account_row(session, company, n))["is_active"] for n in ("4010", "4020", "5010", "1930", "6110")}
    assert states == {"4010": False, "4020": False, "5010": True, "1930": True, "6110": False}

  async def test_includes_used_accounts_only_when_include_used_is_set(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "5010")
    period = await insert_period(session, company, user.id)
    await insert_entry(session, company, user.id, period, [("5010", 3, 0), ("2440", 0, 3)])
    res = await client.post("/bookkeeping/accounts/deactivate", json={"account_numbers": ["5010"], "include_used": True})
    assert res.status_code == 200
    body = res.json()
    assert body["deactivated"] == 1
    assert body["skipped_used"] == []

  async def test_skips_the_update_entirely_when_nothing_qualifies(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "5010")
    period = await insert_period(session, company, user.id)
    await insert_entry(session, company, user.id, period, [("5010", 3, 0), ("2440", 0, 3)])
    before = dict(await account_row(session, company, "5010"))
    res = await client.post("/bookkeeping/accounts/deactivate", json={"account_numbers": ["5010"]})
    assert res.status_code == 200
    body = res.json()
    assert body["deactivated"] == 0
    assert body["skipped_used"] == ["5010"]
    assert dict(await account_row(session, company, "5010")) == before
