"""Port of src/app/api/rules/blocks/__tests__/route.test.ts: the company's hard blocks (accounted#130), against the real
booking_review_rules and the RPCs that write them."""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping import booking_review_rpc, booking_review_rules
from api.bookkeeping.journal_rpc import RpcError
from api.models.user import User
from api.tests.bookkeeping.booking_review_rows import insert_rule
from api.tests.bookkeeping.conftest import anonymous, answers, error_code
from api.tests.bookkeeping.test_booking_review_enforcement import missing_table
from api.tests.fixtures.pg import seed_company
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PATH = "/rules/blocks"


async def rules_of(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM booking_review_rules WHERE company_id = :c ORDER BY created_at, version"), {"c": company})
  return [dict(r) for r in rows.mappings()]


class TestListBlocks:
  async def test_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", PATH)).status_code == 401

  async def test_lists_every_version_of_the_company_blocks_with_whether_the_caller_may_manage_them(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    rule = await insert_rule(
      session, company, user.id, accounts=["6250"], counterparty_key="google cloud", amount_from_sek=5000, vat_treatment="reverse_charge"
    )
    other = await seed_company(session)
    await insert_rule(session, other.company_id, other.user_id, vat_treatment="none")
    res = await client.get(PATH)
    assert res.status_code == 200
    body = res.json()
    assert body["can_manage"] is True
    [listed] = body["data"]
    assert listed["id"] == rule["id"]
    # A number, not the numeric's text.
    assert listed["amount_from_sek"] == 5000 and not isinstance(listed["amount_from_sek"], str)
    assert set(listed) == set(booking_review_rules.BookingReviewRule.__annotations__)

  async def test_a_member_who_is_no_admin_reads_them_but_may_not_manage_them(self, client: httpx.AsyncClient, viewer_company: UUID) -> None:
    assert (await client.get(PATH)).json() == {"data": [], "can_manage": False}

  async def test_reads_as_empty_before_the_table_exists(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await make_company(session, user, role="member")
    monkeypatch.setattr(booking_review_rules, "all_booking_review_rules", missing_table)
    res = await client.get(PATH)
    assert (res.status_code, res.json()) == (200, {"data": [], "can_manage": False})


class TestCreateBlock:
  async def test_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", PATH, json={"accounts": ["6250"]})).status_code == 401

  async def test_refuses_a_member_who_is_not_owner_or_admin(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company = await make_company(session, user, role="member")
    assert (await client.post(PATH, json={"accounts": ["6250"]})).status_code == 403
    assert await rules_of(session, company) == []

  async def test_refuses_a_block_without_any_criterion(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    for body in ({"note": "nothing to match"}, {"accounts": []}, {}):
      assert (await client.post(PATH, json=body)).status_code == 400
    assert await rules_of(session, company) == []

  async def test_refuses_an_account_number_that_is_not_four_digits(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(PATH, json={"accounts": ["625"]})).status_code == 400

  async def test_creates_the_block_through_save_booking_review_rule(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    body = {
      "accounts": ["6250", "5410"],
      "counterparty": "Google Cloud",
      "amount_from_sek": 5000,
      "vat_treatment": "reverse_charge",
      "note": "Kontrollant granskar",
    }
    res = await client.post(PATH, json=body)
    assert res.status_code == 201
    [row] = await rules_of(session, company)
    assert res.json()["data"] == {"id": str(row["id"]), "rule_id": str(row["rule_id"]), "version": 1}
    assert (row["accounts"], row["counterparty_label"], row["counterparty_key"]) == (["5410", "6250"], "Google Cloud", "google cloud")
    assert (row["amount_from_sek"], row["vat_treatment"], row["note"], row["created_by"]) == (5000, "reverse_charge", "Kontrollant granskar", user.id)

  async def test_400_when_the_counterparty_names_no_one(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post(PATH, json={"counterparty": "Internet bet"})
    assert (res.status_code, error_code(res)) == (400, "VALIDATION_ERROR")
    assert res.json()["error"]["details"]["field"] == "counterparty"
    assert await rules_of(session, company) == []

  async def test_403_when_the_database_refuses_the_caller(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, booking_review_rpc, "save_booking_review_rule", RpcError("BOOKING_REVIEW_RULE_FORBIDDEN", "42501"))
    res = await client.post(PATH, json={"vat_treatment": "none"})
    assert (res.status_code, error_code(res)) == (403, "FORBIDDEN")
    assert res.json()["error"]["message"] == "Bara företagets ägare eller en administratör kan lägga till eller arkivera spärrar."


class TestArchiveBlock:
  async def test_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "DELETE", f"{PATH}/{uuid4()}")).status_code == 401

  async def test_refuses_a_member_who_is_not_owner_or_admin(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company = await make_company(session, user, role="member")
    rule = await insert_rule(session, company, user.id, accounts=["6250"])
    assert (await client.delete(f"{PATH}/{rule['rule_id']}")).status_code == 403
    assert (await rules_of(session, company))[0]["revoked_at"] is None

  async def test_rejects_a_malformed_id(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.delete(f"{PATH}/nope")
    assert (res.status_code, error_code(res)) == (400, "VALIDATION_ERROR")

  async def test_archives_the_block_once_through_archive_booking_review_rule(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    rule = await insert_rule(session, company, user.id, accounts=["6250"])
    res = await client.delete(f"{PATH}/{rule['rule_id']}")
    assert (res.status_code, res.json()["data"]) == (200, rule)
    [row] = await rules_of(session, company)
    assert (row["revoked_reason"], row["revoked_by"]) == ("archived", user.id)
    assert (await client.delete(f"{PATH}/{rule['rule_id']}")).status_code == 404

  async def test_404_for_a_block_that_does_not_exist_or_is_another_companys(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    other = await seed_company(session)
    foreign = await insert_rule(session, other.company_id, other.user_id, accounts=["6250"])
    for rule_id in (uuid4(), foreign["rule_id"]):
      res = await client.delete(f"{PATH}/{rule_id}")
      assert (res.status_code, error_code(res)) == (404, "NOT_FOUND")
    assert (await rules_of(session, other.company_id))[0]["revoked_at"] is None
