"""Approved register changes: customers, recurring schedules, articles, suppliers, orders, accounts, dimensions, service accounts, grants and
reconciliation. Ports of src/lib/pending-operations/__tests__/{account-and-note-executors,dimension-rule-executor,settings-dimensions-executor,
revoke-service-account-executor,grant-executors,reconciliation-match-executor,reconciliation-residual-executor}.test.ts and the create_customer
part of executors.test.ts; the recurring, order and article executors have no suite of their own in Accounted."""

from copy import deepcopy
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.agent.pending.commit import reconciliation
from api.reconciliation.actions import MatchPairsResult
from api.reconciliation.residual import ReconciliationResidualError
from api.settings import settings
from api.tests.agent.commit_world import KEY, PERSON, CommitWorld
from api.tests.agent.conftest import Calls, insert_row, scalars, set_role
from api.tests.auth.test_service_accounts import insert_account
from api.tests.fixtures.pg import insert_cash_account

pytestmark = pytest.mark.asyncio

MISSING = "00000000-0000-4000-8000-000000000000"
CIPHERTEXT = "0a1b2c3d" * 10


class TestCustomers:
  async def create(self, world: CommitWorld, **params: Any) -> dict[str, Any]:
    data = await world.done("create_customer", {"name": "Kund AB", "customer_type": "swedish_business", **params})
    return await world.row("customers", data["customer_id"])

  async def test_stores_the_staged_number_and_null_without_one(self, world: CommitWorld) -> None:
    assert (await self.create(world, customer_number="K-1001"))["customer_number"] == "K-1001"
    assert (await self.create(world, name="Annan AB"))["customer_number"] is None

  async def test_refuses_a_number_that_is_too_long(self, world: CommitWorld) -> None:
    approved = await world.approve("create_customer", {"name": "x", "customer_type": "swedish_business", "customer_number": "K" * 33})
    assert (approved.refusal, await world.count("customers")) == ((400, None, "rejected"), 0)

  async def test_reads_the_params_of_an_operation_staged_in_the_old_shape(self, world: CommitWorld) -> None:
    row = await self.create(world, address="Storgatan 1", payment_terms=14, email=None)
    assert (row["address_line1"], row["default_payment_terms"]) == ("Storgatan 1", 14)

  async def test_a_personnummer_is_stored_as_its_ciphertext_only(self, world: CommitWorld) -> None:
    row = await self.create(world, customer_type="individual", personal_number_encrypted=CIPHERTEXT)
    assert row["personal_number"] == CIPHERTEXT
    plain = {"name": "Anna", "customer_type": "individual", "personal_number_encrypted": "19850101-2384"}
    assert (await world.approve("create_customer", plain)).refusal == (400, None, "rejected")

  async def test_a_personnummer_given_as_org_number(self, world: CommitWorld) -> None:
    row = await self.create(world, name="Anna", customer_type="individual", org_number="19850101-2384")
    assert (row["org_number"], row["personal_number"] not in (None, "19850101-2384")) == (None, True)
    approved = await world.approve("create_customer", {"name": "x", "customer_type": "eu_business", "org_number": "19850101-2384"})
    assert approved.row["status"] == "rejected"
    # A sole trader's org number is their personnummer.
    assert (await self.create(world, org_number="850101-2384"))["org_number"]

  async def test_updates_the_approved_fields_and_answers_the_masked_record(self, world: CommitWorld) -> None:
    customer = await world.customer(email="old@example.se")
    data = await world.done("update_customer", {"customer_id": customer, "changes": {"email": "ny@example.se"}})
    assert (data["customer_id"], data["email"], "personal_number" in data) == (customer, "ny@example.se", False)
    row = await world.row("customers", customer)
    assert (row["email"], row["name"]) == ("ny@example.se", "Kund AB")

  @pytest.mark.parametrize("changes", [None, {"personal_number": "19850101-2384"}, {"company_id": MISSING}, {"personal_number_encrypted": "x"}])
  async def test_refuses_changes_outside_the_register(self, world: CommitWorld, changes: Any) -> None:
    approved = await world.approve("update_customer", {"customer_id": await world.customer(), "changes": changes})
    assert approved.refusal == (400, None, "rejected")

  async def test_refuses_another_companys_customer(self, world: CommitWorld) -> None:
    approved = await world.approve("update_customer", {"customer_id": MISSING, "changes": {"name": "x"}})
    assert (approved.result["http_status"], approved.row["status"]) == (404, "rejected")


class TestRecurringSchedules:
  LINE = {"description": "Hosting", "quantity": 1, "unit": "st", "unit_price": 100, "vat_rate": 25}

  def staged(self, customer: str, **more: Any) -> dict[str, Any]:
    return {"customer_id": customer, "name": "Hosting", "day_of_month": 1, "items": [deepcopy(self.LINE)], **more}

  async def test_creates_the_schedule_with_its_lines(self, world: CommitWorld) -> None:
    customer = await world.customer(email="kund@example.se")
    data = await world.done("create_recurring_schedule", self.staged(customer, auto_send=True))
    assert (data["customer_id"], data["status"], data["item_count"], data["auto_send"]) == (customer, "active", 1, True)
    row = await world.row("recurring_invoice_schedules", data["recurring_schedule_id"])
    assert (str(row["next_run_date"]), row["day_of_month"]) == (data["next_run_date"], 1)
    lines = await scalars(world.session, "SELECT description FROM recurring_invoice_schedule_items WHERE schedule_id = :id", id=row["id"])
    assert lines == ["Hosting"]

  async def test_refuses_an_unknown_customer_and_auto_send_without_an_email(self, world: CommitWorld) -> None:
    assert (await world.approve("create_recurring_schedule", self.staged(MISSING))).refusal == (404, None, "rejected")
    customer = await world.customer()
    assert (await world.approve("create_recurring_schedule", self.staged(customer, auto_send=True))).refusal == (400, None, "rejected")
    foreign = self.staged(customer, items=[{**self.LINE, "article_id": MISSING}])
    assert (await world.approve("create_recurring_schedule", foreign)).refusal == (400, None, "rejected")
    assert await world.count("recurring_invoice_schedules") == 0

  async def test_updates_fields_and_replaces_lines(self, world: CommitWorld) -> None:
    created = await world.done("create_recurring_schedule", self.staged(await world.customer()))
    schedule = str(created["recurring_schedule_id"])
    data = await world.done("update_recurring_schedule", {"schedule_id": schedule, "changes": {"name": "Drift"}})
    assert (data["updated_fields"], data["items_replaced"], "next_run_date" in data) == (["name"], False, False)
    lines = [{**self.LINE, "description": text} for text in ("Drift", "Support")]
    data = await world.done("update_recurring_schedule", {"schedule_id": schedule, "changes": {"items": lines, "day_of_month": 15}})
    assert (data["item_count"], data["next_run_date"][-2:]) == (2, "15")
    data = await world.done("update_recurring_schedule", {"schedule_id": schedule, "changes": {"status": "paused"}})
    assert data["status"] == "paused"
    row = await world.row("recurring_invoice_schedules", schedule)
    assert (row["name"], row["status"], row["day_of_month"]) == ("Drift", "paused", 15)

  async def test_refuses_an_unknown_schedule_an_empty_change_and_a_date_off_its_day(self, world: CommitWorld) -> None:
    assert (await world.approve("update_recurring_schedule", {"schedule_id": MISSING, "changes": {"name": "x"}})).refusal[0] == 404
    schedule = str((await world.done("create_recurring_schedule", self.staged(await world.customer())))["recurring_schedule_id"])
    for changes in ({}, {"next_run_date": "2027-06-20"}):
      assert (await world.approve("update_recurring_schedule", {"schedule_id": schedule, "changes": changes})).refusal == (400, None, "rejected")


class TestArticlesAndSuppliers:
  async def test_creates_and_updates_an_article(self, world: CommitWorld) -> None:
    await world.chart("3001")
    created = await world.done("create_article", {"name": "Konsulttid", "unit": "tim", "price_excl_vat": 1000, "vat_rate": 25})
    article = str(created["article_id"])
    assert created["article_number"]
    assert await world.done("update_article", {"article_id": article, "name": "Rådgivning"}) == {"article_id": created["article_id"]}
    assert (await world.row("articles", article))["name"] == "Rådgivning"
    assert (await world.approve("update_article", {"article_id": "nej", "name": "x"})).refusal == (400, None, "rejected")

  async def test_creates_a_supplier(self, world: CommitWorld) -> None:
    data = await world.done("create_supplier", {"name": "Telia", "supplier_type": "swedish_business"})
    assert (await world.row("suppliers", data["supplier_id"]))["name"] == "Telia"
    assert (await world.approve("create_supplier", {"supplier_type": "swedish_business"})).refusal == (400, None, "rejected")


class TestSalesOrders:
  async def order(self, world: CommitWorld) -> dict[str, Any]:
    line = {"description": "Stol", "quantity": 4, "unit": "st", "unit_price": 250, "vat_rate": 25}
    return await world.done("create_sales_order", {"customer_id": await world.customer(), "order_date": "2026-06-01", "items": [line]})

  async def test_goes_from_order_to_delivery_to_invoice(self, world: CommitWorld) -> None:
    created = await self.order(world)
    order = str(created["sales_order_id"])
    assert (created["status"], float(created["total"]), created["currency"]) == ("draft", 1250, "SEK")
    confirmed = await world.done("transition_sales_order", {"sales_order_id": order, "action": "confirm"})
    assert (confirmed["status"], confirmed["action"]) == ("confirmed", "confirm")
    (line,) = await scalars(world.session, "SELECT id::text FROM sales_order_items WHERE sales_order_id = CAST(:id AS uuid)", id=order)
    lines = [{"sales_order_item_id": line, "delivered_qty": 4}]
    delivered = await world.done("register_sales_order_delivery", {"sales_order_id": order, "lines": lines})
    assert delivered["order_number"] == created["order_number"]
    invoiced = await world.done("create_invoice_from_sales_order", {"sales_order_id": order})
    assert (invoiced["invoice_number"], float(invoiced["total"]), invoiced["order_number"]) == (None, 1250, created["order_number"])
    assert (await world.row("invoices", invoiced["invoice_id"]))["status"] == "draft"
    # Every line is invoiced: the same approval again bills nothing twice.
    again = await world.approve("create_invoice_from_sales_order", {"sales_order_id": order})
    assert (again.row["status"], await world.count("invoices")) == ("rejected", 1)

  async def test_an_order_that_moved_since_the_staging_is_refused_with_its_code(self, world: CommitWorld) -> None:
    order = str((await self.order(world))["sales_order_id"])
    await world.done("transition_sales_order", {"sales_order_id": order, "action": "confirm"})
    approved = await world.approve("transition_sales_order", {"sales_order_id": order, "action": "confirm"})
    assert (approved.result["code"], approved.row["status"]) == ("SALES_ORDER_INVALID_STATE", "rejected")


class TestAccounts:
  ACCOUNT = {"account_number": "5411", "account_name": "Småinventarier", "account_type": "expense", "normal_balance": "debit"}

  async def account(self, world: CommitWorld, number: str = "5411") -> dict[str, Any]:
    sql = "SELECT row_to_json(a) FROM chart_of_accounts a WHERE company_id = :c AND account_number = :n"
    return (await scalars(world.session, sql, c=world.company, n=number))[0]

  async def test_creates_the_account_once(self, world: CommitWorld) -> None:
    await world.done("create_account", self.ACCOUNT)
    row = await self.account(world)
    assert (row["account_name"], row["account_class"], row["account_group"], row["is_system_account"]) == ("Småinventarier", 5, "54", False)
    approved = await world.approve("create_account", self.ACCOUNT)
    assert (approved.result["status"], approved.result["http_status"], approved.row["status"]) == ("rejected", 409, "rejected")

  async def test_params_resolved_at_staging_still_commit(self, world: CommitWorld) -> None:
    await world.done("create_account", {**self.ACCOUNT, "plan_type": "k2", "description": "Legacy", "default_vat_rate": 0.25})
    row = await self.account(world)
    assert (row["plan_type"], row["description"], float(row["default_vat_rate"])) == ("full_bas", "Legacy", 0.25)

  @pytest.mark.parametrize("bad", [{"account_type": "money"}, {"account_number": "54"}, {"account_type": "revenue"}])
  async def test_refuses_a_tampered_type_or_number_and_a_type_the_class_does_not_hold(self, world: CommitWorld, bad: dict[str, Any]) -> None:
    approved = await world.approve("create_account", {**self.ACCOUNT, **bad})
    assert (approved.result["http_status"], approved.row["status"]) == (400, "rejected")
    assert await world.count("chart_of_accounts", "account_number IN ('54', '5411')") == 0

  @pytest.mark.parametrize(("number", "kind"), [("8311", "revenue"), ("2151", "untaxed_reserves")])
  async def test_takes_the_types_classes_8_and_2_may_hold(self, world: CommitWorld, number: str, kind: str) -> None:
    await world.done("create_account", {**self.ACCOUNT, "account_number": number, "account_type": kind, "normal_balance": "credit"})
    assert (await self.account(world, number))["account_type"] == kind

  async def test_updates_only_the_given_fields_and_an_empty_text_clears_one(self, world: CommitWorld) -> None:
    await world.done("create_account", {**self.ACCOUNT, "description": "Datorer"})
    await world.done("update_account", {"account_number": "5411", "account_name": "Datorer och skärmar"})
    row = await self.account(world)
    assert (row["account_name"], row["description"]) == ("Datorer och skärmar", "Datorer")
    await world.done("update_account", {"account_number": "5411", "description": ""})
    assert (await self.account(world))["description"] is None

  async def test_refuses_an_unknown_account_and_an_empty_change(self, world: CommitWorld) -> None:
    assert (await world.approve("update_account", {"account_number": "5499", "account_name": "x"})).refusal[0] == 404
    await world.done("create_account", self.ACCOUNT)
    approved = await world.approve("update_account", {"account_number": "5411"})
    assert (approved.result["http_status"], approved.row["status"]) == (400, "rejected")


class TestDimensions:
  async def dimension(self, world: CommitWorld, number: int = 6) -> str:
    return (await scalars(world.session, "SELECT id::text FROM dimensions WHERE company_id = :c AND sie_dim_no = :n", c=world.company, n=number))[0]

  async def test_a_value_that_is_already_there_is_a_success(self, world: CommitWorld) -> None:
    first = await world.done("create_dimension_value", {"sie_dim_no": "6", "code": "P1", "name": "Projekt 1"})
    assert (first["code"], first["is_active"], first["already_existed"]) == ("P1", True, False)
    again = await world.done("create_dimension_value", {"sie_dim_no": 6, "code": "P1", "name": "Annat namn"})
    assert (again["name"], again["already_existed"], str(again["dimension_value_id"])) == ("Projekt 1", True, str(first["dimension_value_id"]))

  async def test_an_agent_never_makes_a_new_dimension_or_an_unportable_code(self, world: CommitWorld) -> None:
    approved = await world.approve("create_dimension_value", {"sie_dim_no": 42, "code": "X", "name": "X"})
    assert (approved.refusal, approved.result["error"].startswith("Okänd dimension 42.")) == ((400, None, "rejected"), True)
    assert (await world.approve("create_dimension_value", {"sie_dim_no": 6, "code": "P 1", "name": "X"})).refusal == (400, None, "rejected")
    dated = {"sie_dim_no": 1, "code": "K1", "name": "Kontor", "start_date": "2026-01-01"}
    assert (await world.approve("create_dimension_value", dated)).refusal == (400, "DIMENSION_VALUE_DATES_NOT_ALLOWED", "rejected")

  async def test_a_rule_is_created_validated_and_deleted_once(self, world: CommitWorld) -> None:
    value = await world.done("create_dimension_value", {"sie_dim_no": 6, "code": "P1", "name": "Projekt 1"})
    await world.chart("4010")
    params = {"account_number": "4010", "dimension_id": await self.dimension(world), "rule_type": "required"}
    approved = await world.approve("create_dimension_rule", {**params, "value_id": str(value["dimension_value_id"])})
    assert (approved.result["code"], await world.count("account_dimension_rules")) == ("VALIDATION_ERROR", 0)
    rule = (await world.done("create_dimension_rule", params))["rule"]
    assert rule["dimension_name"] == (await world.row("dimensions", params["dimension_id"]))["name"]
    gone = {"account_dimension_rule_id": str(rule["account_dimension_rule_id"])}
    await world.done("delete_dimension_rule", gone)
    assert (await world.approve("delete_dimension_rule", gone)).refusal == (404, "DIMENSION_RULE_NOT_FOUND", "rejected")

  async def test_turning_dimensions_on_registers_the_codes_on_posted_lines_as_archived(self, world: CommitWorld) -> None:
    await world.chart("1930", "5410")
    lines = [
      {"account_number": "5410", "debit_amount": 100, "credit_amount": 0, "dimensions": {"6": "GAMMAL"}},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 100},
    ]
    await world.done("create_voucher", {"entry_date": "2026-06-01", "description": "Köp", "lines": lines})
    await world.done("update_company_settings", {"dimensions_enabled": True})
    assert await scalars(world.session, "SELECT is_active FROM dimension_values WHERE company_id = :c AND code = 'GAMMAL'", c=world.company) == [False]

  async def test_retags_posted_lines_and_says_what_it_could_not(self, world: CommitWorld) -> None:
    await world.settings(dimensions_enabled=True)
    await world.done("create_dimension_value", {"sie_dim_no": 6, "code": "P1", "name": "Projekt 1"})
    entry = await world.voucher(("5410", 100, 0), ("1930", 0, 100))
    sql = "SELECT id::text FROM journal_entry_lines WHERE journal_entry_id = CAST(:id AS uuid) AND account_number = '5410'"
    (line,) = await scalars(world.session, sql, id=entry)
    params = {"line_ids": [line, MISSING], "dimensions": {"6": "P1"}, "mode": "merge", "reason": "Rätt projekt"}
    data = await world.done("retag_line_dimensions", params)
    assert (data["retagged"], data["failed_count"], bool(data["warning"])) == (1, 1, True)
    assert (await world.row("journal_entry_lines", line))["dimensions"] == {"6": "P1"}
    approved = await world.approve("retag_line_dimensions", {**params, "line_ids": [MISSING]})
    assert approved.refusal == (400, "DIMENSION_RETAG_FAILED", "rejected")


class TestRevokeServiceAccount:
  @pytest_asyncio.fixture
  async def account(self, world: CommitWorld) -> str:
    return str(await insert_account(world.session, world.company, world.tenant.user_id, name="Nattlig synk"))

  @pytest.mark.parametrize(("commit_method", "actor"), [("user_accept", PERSON), ("api_key", KEY)])
  async def test_revokes_as_the_approver_through_their_credential(self, world: CommitWorld, account: str, commit_method: str, actor: Any) -> None:
    data = await world.done("revoke_service_account", {"service_account_id": account}, commit_method=commit_method, actor=actor)
    assert (str(data["service_account_id"]), data["name"], data["status"]) == (account, "Nattlig synk", "revoked")
    assert str(data["revoked_by"]) == str(world.tenant.user_id)
    assert (await world.row("service_accounts", account))["revoked_at"] is not None

  async def test_never_by_a_service_accounts_own_key(self, world: CommitWorld, account: str) -> None:
    approved = await world.approve("revoke_service_account", {"service_account_id": account}, actor={"type": "service_account", "label": "Synk"})
    assert approved.refusal == (403, "SERVICE_ACCOUNT_KEY_NOT_PERMITTED", "pending")
    assert (await world.row("service_accounts", account))["revoked_at"] is None

  async def test_a_members_approval_keeps_it_pending(self, world: CommitWorld, account: str) -> None:
    await set_role(world.session, world.tenant, "member")
    approved = await world.approve("revoke_service_account", {"service_account_id": account})
    assert (approved.result["http_status"], approved.row["status"]) == (403, "pending")
    assert (await world.row("service_accounts", account))["revoked_at"] is None

  async def test_refuses_another_companys_account_and_tampered_params(self, world: CommitWorld) -> None:
    approved = await world.approve("revoke_service_account", {"service_account_id": MISSING})
    assert (approved.result["status"], approved.result["http_status"]) == ("rejected", 404)
    assert (await world.approve("revoke_service_account", {"service_account_id": "nej"})).refusal == (400, None, "rejected")


BANK_RULE: dict[str, Any] = {
  "operation_type": "categorize_transaction",
  "counterparty_key": "spotify",
  "counterparty_label": "Spotify AB",
  "pattern": {
    "direction": "out",
    "category": "expense_software",
    "vat_treatment": "standard_25",
    "reverse_charge_kind": None,
    "account_number": "5420",
    "line_accounts": ["1930", "2641", "5420"],
  },
  "amount_limit_sek": 200,
  "monthly_limit_sek": None,
  "credential": {"kind": "any"},
}
SUPPLIER_RULE: dict[str, Any] = {
  "operation_type": "create_supplier_invoice_from_inbox",
  "supplier_id": "5b6c1d2e-0000-4000-8000-0000000000a1",
  "counterparty_label": "Telia Company AB",
  "pattern": {
    "vat_treatment": "standard_25",
    "reverse_charge_kind": None,
    "item_lines": ["6212:25"],
    "line_accounts": ["2440", "2641", "6212"],
  },
  "amount_limit_sek": 500,
  "credential": {"kind": "api_key", "api_key_id": "5b6c1d2e-0000-4000-8000-0000000000b2"},
}


def changed(rule: dict[str, Any], pattern: dict[str, Any] | None = None, **top: Any) -> dict[str, Any]:
  return {**rule, "pattern": {**rule["pattern"], **(pattern or {})}, **top}


class TestGrants:
  @pytest_asyncio.fixture(autouse=True)
  async def _ground(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """Grants on, and the accounts, the supplier and the key the rules name."""
    monkeypatch.setattr(settings, "GRANT_SUGGESTIONS", True)
    await world.chart("1930", "2440", "2641", "5420", "6212")
    own = {"company_id": world.company, "user_id": world.tenant.user_id}
    await insert_row(world.session, "suppliers", id=SUPPLIER_RULE["supplier_id"], name="Telia Company AB", supplier_type="swedish_business", **own)
    key = {"id": SUPPLIER_RULE["credential"]["api_key_id"], "key_hash": "0" * 64, "key_prefix": "gnubok_sk_test", "name": "Agent"}
    await insert_row(world.session, "api_keys", **key, **own)

  async def grant(self, world: CommitWorld, data: dict[str, Any]) -> dict[str, Any]:
    return await world.row("company_grants", data["grant_id"])

  async def test_a_bank_line_rule_accepted_by_a_person(self, world: CommitWorld) -> None:
    approved = await world.approve("create_grant", BANK_RULE)
    assert approved.data == {
      "grant_id": approved.data["grant_id"],
      "version": 1,
      "superseded_grant_id": None,
      "counterparty_label": "Spotify AB",
      "amount_limit_sek": 200,
      "valid_from": approved.data["valid_from"],
    }
    grant = await self.grant(world, approved.data)
    assert (UUID(str(grant["accepted_by"])), grant["accepted_actor_type"], grant["accepted_actor_label"], str(grant["pending_operation_id"])) == (
      world.tenant.user_id,
      *PERSON.values(),
      approved.id,
    )
    assert (grant["counterparty_key"], grant["direction"], grant["account_number"], grant["credential_scope"]) == ("spotify", "out", "5420", "any")
    assert (grant["supplier_id"], float(grant["amount_limit_sek"]), grant["line_accounts"]) == (None, 200, ["1930", "2641", "5420"])
    # A second decision on the counterparty supersedes the rule.
    second = await world.done("create_grant", {**BANK_RULE, "amount_limit_sek": 300})
    assert (second["version"], str(second["superseded_grant_id"])) == (2, approved.data["grant_id"])
    assert (await self.grant(world, approved.data))["revoked_reason"] == "superseded"

  async def test_a_supplier_rule_accepted_by_a_person(self, world: CommitWorld) -> None:
    grant = await self.grant(world, await world.done("create_grant", SUPPLIER_RULE))
    supplier = SUPPLIER_RULE["supplier_id"]
    assert (grant["counterparty_key"], str(grant["supplier_id"]), grant["item_lines"], grant["direction"]) == (
      f"supplier:{supplier}",
      supplier,
      ["6212:25"],
      "out",
    )
    assert (grant["category"], grant["account_number"], grant["credential_scope"]) == (None, None, "api_key")
    assert str(grant["credential_id"]) == SUPPLIER_RULE["credential"]["api_key_id"]

  @pytest.mark.parametrize("rule", [BANK_RULE, SUPPLIER_RULE])
  async def test_no_agent_ever_accepts_one(self, world: CommitWorld, rule: dict[str, Any]) -> None:
    for actor in (*({"type": kind} for kind in ("api_key", "mcp_oauth", "agent_chat", "service_account")), None):
      approved = await world.approve("create_grant", rule, commit_method="api_key", actor=actor)
      assert approved.refusal == (403, "GRANT_NEEDS_PERSON", "pending"), actor
    assert await world.count("company_grants") == 0

  @pytest.mark.parametrize("rule", [BANK_RULE, SUPPLIER_RULE])
  async def test_none_while_grants_are_off(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch, rule: dict[str, Any]) -> None:
    monkeypatch.setattr(settings, "GRANT_SUGGESTIONS", False)
    assert (await world.approve("create_grant", rule)).refusal == (409, "GRANTS_SWITCHED_OFF", "rejected")
    assert await world.count("company_grants") == 0

  @pytest.mark.parametrize(
    "rule",
    [
      changed(BANK_RULE, {"category": "expense_representation"}),
      changed(BANK_RULE, {"line_accounts": ["1930", "2641"]}),
      changed(BANK_RULE, monthly_limit_sek=100),
      changed(SUPPLIER_RULE, counterparty_key="telia"),
      changed(SUPPLIER_RULE, {"item_lines": ["6212:20"]}),
      changed(SUPPLIER_RULE, {"item_lines": ["6540:25"]}),
      changed(SUPPLIER_RULE, {"vat_treatment": "reverse_charge"}),
    ],
  )
  async def test_refuses_tampered_params(self, world: CommitWorld, rule: dict[str, Any]) -> None:
    assert (await world.approve("create_grant", rule)).refusal == (400, None, "rejected")
    assert await world.count("company_grants") == 0

  async def test_the_databases_refusal_decides_what_becomes_of_the_proposal(self, world: CommitWorld) -> None:
    # Representation passes the params' own rules; the decision refuses it.
    lines = {"item_lines": ["6071:25"], "line_accounts": ["2440", "2641", "6071"]}
    approved = await world.approve("create_grant", changed(SUPPLIER_RULE, lines))
    assert (approved.result["code"], approved.row["status"]) == ("GRANT_INVALID", "rejected")
    await set_role(world.session, world.tenant, "member")
    assert (await world.approve("create_grant", BANK_RULE)).refusal == (403, "GRANT_ADMIN_REQUIRED", "pending")
    assert await world.count("company_grants") == 0

  @pytest.mark.parametrize("how", [{}, {"commit_method": "api_key", "actor": KEY}])
  async def test_anyone_may_revoke_also_while_grants_are_off(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch, how: dict[str, Any]) -> None:
    grant = (await world.done("create_grant", BANK_RULE))["grant_id"]
    entry = await world.voucher(("5420", 99, 0), ("1930", 0, 99))
    use = {"company_id": world.company, "grant_id": grant, "grant_version": 1, "amount_sek": 99, "entry_date": date(2026, 6, 1), "journal_entry_id": entry}
    use |= {"api_key_id": SUPPLIER_RULE["credential"]["api_key_id"], "transaction_id": await world.transaction(-99)}
    operation = await world.stage("categorize_transaction", {})
    await insert_row(world.session, "company_grant_uses", pending_operation_id=operation, status="committed", committed_at=datetime.now(UTC), **use)
    monkeypatch.setattr(settings, "GRANT_SUGGESTIONS", False)
    data = await world.done("revoke_grant", {"grant_id": grant}, **how)
    assert (data["grant_id"], data["changed"], data["postings_count"], data["operation_type"]) == (grant, True, 1, "categorize_transaction")
    (posting,) = data["postings"]
    assert (str(posting["journal_entry_id"]), float(posting["amount_sek"]), posting["voucher"]) == (entry, 99, "A1")
    revoked = await world.row("company_grants", grant)
    assert (revoked["revoked_reason"], UUID(str(revoked["revoked_by"]))) == ("revoked", world.tenant.user_id)
    assert (await world.done("revoke_grant", {"grant_id": grant}))["changed"] is False

  async def test_a_revoke_of_no_grant_is_rejected(self, world: CommitWorld) -> None:
    approved = await world.approve("revoke_grant", {"grant_id": MISSING})
    assert (approved.result["status"], approved.refusal) == ("rejected", (404, "GRANT_NOT_FOUND", "rejected"))

  async def test_a_grant_carries_only_a_keys_own_operation_of_a_type_it_covers(self, world: CommitWorld) -> None:
    grant = {"grant_id": MISSING, "grant_version": 1}
    for operation_type, actor in (("create_voucher", KEY), ("categorize_transaction", PERSON)):
      assert (await world.approve(operation_type, grant=grant, actor=actor)).refusal == (403, "GRANT_NOT_APPLICABLE", "pending")


class TestReconciliation:
  @pytest_asyncio.fixture(autouse=True)
  async def account(self, world: CommitWorld) -> UUID:
    await world.chart("1930", "5410", "6570")
    return await insert_cash_account(world.session, world.company, "1930", is_primary=True)

  async def test_links_the_staged_pair_and_takes_it_apart(self, world: CommitWorld, account: UUID) -> None:
    row = await world.transaction(-100, cash_account_id=account)
    entry = await world.voucher(("5410", 100, 0), ("1930", 0, 100))
    key = f"bank:{account}"
    data = await world.done("reconciliation_match", {"account_key": key, "pairs": [{"external_ids": [row], "journal_entry_ids": [entry]}]})
    assert (data["account_key"], len(data["applied"])) == (key, 1)
    assert str((await world.row("transactions", row))["journal_entry_id"]) == entry
    await world.done("reconciliation_unmatch", {"account_key": key, "external_id": row})
    assert (await world.row("transactions", row))["journal_entry_id"] is None
    assert (await world.row("journal_entries", entry))["status"] == "posted"

  async def test_hands_the_service_the_split_pair_as_staged(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    match = Calls(MatchPairsResult(dry_run=False, applied=[{"external_id": "t1"}]))
    monkeypatch.setattr(reconciliation, "match_pairs", match)
    allocations = [{"journal_entry_id": "je-1", "amount": -60}, {"journal_entry_id": "je-2", "amount": -40}]
    pair = {"external_ids": ["t1"], "journal_entry_ids": ["je-1", "je-2"], "allocations": allocations}
    await world.done("reconciliation_match", {"account_key": "k", "pairs": [pair]})
    assert match.seen[0][0][4] == {"pairs": [pair]}

  async def test_a_pair_of_verifikat_that_settled_is_no_failure(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reconciliation, "match_pairs", Calls(MatchPairsResult(dry_run=False, settled=[{"journal_entry_ids": ["je-1", "je-2"]}])))
    data = await world.done("reconciliation_match", {"account_key": "k", "pairs": [{"external_ids": [], "journal_entry_ids": ["je-1", "je-2"]}]})
    assert data["settled"] == [{"journal_entry_ids": ["je-1", "je-2"]}]

  async def test_a_pair_that_no_longer_matches_is_rejected_with_its_code(self, world: CommitWorld, account: UUID) -> None:
    row = await world.transaction(-100, cash_account_id=account)
    pairs = [{"external_ids": [row], "journal_entry_ids": [MISSING]}]
    approved = await world.approve("reconciliation_match", {"account_key": f"bank:{account}", "pairs": pairs})
    assert (approved.result["status"], approved.result["http_status"], bool(approved.result["code"])) == ("rejected", 409, True)
    assert (await world.row("transactions", row))["journal_entry_id"] is None

  async def test_an_account_the_company_does_not_have(self, world: CommitWorld) -> None:
    params = {
      "reconciliation_unmatch": {"external_id": MISSING},
      "reconciliation_signoff": {"through_date": "2026-06-30"},
      "reconciliation_residual": {"external_ids": [MISSING], "journal_entry_id": MISSING, "kind": "bank_fee"},
    }
    for operation_type, more in params.items():
      assert (await world.approve(operation_type, {"account_key": f"bank:{MISSING}", **more})).refusal[0] == 404, operation_type
      assert (await world.approve(operation_type, {"account_key": f"bank:{MISSING}"})).refusal == (400, None, "rejected"), operation_type

  async def test_signs_the_account_off(self, world: CommitWorld, account: UUID) -> None:
    params = {"account_key": f"bank:{account}", "through_date": "2026-06-30", "force": True, "external_balance": 0, "note": "Nytt konto"}
    data = await world.done("reconciliation_signoff", params)
    assert str(data["signoff"]["through_date"]) == "2026-06-30"

  async def test_books_the_residual_as_a_fee_and_links_the_selection(self, world: CommitWorld, account: UUID) -> None:
    row = await world.transaction(-102, cash_account_id=account)
    entry = await world.voucher(("5410", 100, 0), ("1930", 0, 100))
    params = {"account_key": f"bank:{account}", "external_ids": [row], "journal_entry_id": entry, "kind": "bank_fee"}
    data = await world.done("reconciliation_residual", params)
    assert await world.lines(data["residual_journal_entry_id"]) == {"1930": -2, "6570": 2}
    assert abs(float(data["residual_amount"])) == 2

  @pytest.mark.parametrize(("code", "status"), [("RESIDUAL_TOO_LARGE", 400), ("RESIDUAL_ROWS_NOT_FOUND", 404)])
  async def test_a_residual_refusal_keeps_its_code(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch, code: str, status: int) -> None:
    monkeypatch.setattr(reconciliation, "book_residual_and_link", Calls(ReconciliationResidualError("Nej.", code)))
    params = {"account_key": "k", "external_ids": ["x"], "journal_entry_id": "y", "kind": "bank_fee"}
    assert (await world.approve("reconciliation_residual", params)).refusal == (status, code, "rejected")
