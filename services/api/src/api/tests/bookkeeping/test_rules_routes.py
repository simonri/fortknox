"""Port of src/app/api/rules/__tests__/route.test.ts (8 cases): the Regler list, one rule with this year's matches,
and the ladder PATCH, against real categorization_templates and transactions rows. Plus model.ts aliasPatterns, which
the match query is built from."""

from datetime import UTC, date, datetime
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping.rules_service import alias_patterns
from api.models.user import User
from api.tests.bookkeeping.conftest import anonymous
from api.tests.fixtures.pg import insert_transaction
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def rule(session: AsyncSession, company: UUID, user: User, *, occurrence_count: int = 14, name: str = "google cloud emea") -> UUID:
  rule_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO categorization_templates (id, user_id, company_id, counterparty_name, counterparty_aliases, debit_account, credit_account,
                                            vat_treatment, category, occurrence_count, confidence, source, mode)
      VALUES (:id, :u, :c, :n, ARRAY['GOOGLE CLOUD EMEA'], '6540', '1930', 'reverse_charge', 'expense_software', :oc, 0.9, 'auto_learned', 'propose')
    """),
    {"id": rule_id, "u": user.id, "c": company, "n": name, "oc": occurrence_count},
  )
  return rule_id


class TestListRules:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/rules")).status_code == 401

  async def test_lists_the_company_rules_most_used_first(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    rare = await rule(session, company, user, occurrence_count=2, name="spotify")
    common = await rule(session, company, user, occurrence_count=14)
    res = await client.get("/rules")
    assert res.status_code == 200
    data = res.json()["data"]
    assert [r["id"] for r in data] == [str(common), str(rare)]
    assert data[0]["mode"] == "propose"
    assert data[0]["counterparty_aliases"] == ["GOOGLE CLOUD EMEA"]
    assert "is_active" not in data[0]


class TestGetRule:
  async def test_rejects_a_malformed_id(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get("/rules/nope")).status_code == 400

  async def test_returns_404_for_a_rule_of_another_company(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    other = await make_company(session, user, name="Annat AB", active=False)
    foreign = await rule(session, other, user)
    assert (await client.get(f"/rules/{foreign}")).status_code == 404

  async def test_returns_the_rule_with_this_years_matches_by_bank_text(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    rule_id = await rule(session, company, user)
    this_year = datetime.now(UTC).year
    hit = await insert_transaction(session, company, user.id, amount=-412, transaction_date=date(this_year, 1, 2), description="GOOGLE CLOUD EMEA")
    last_year = await insert_transaction(session, company, user.id, transaction_date=date(this_year - 1, 12, 30), description="GOOGLE CLOUD EMEA")
    other_text = await insert_transaction(session, company, user.id, transaction_date=date(this_year, 1, 3), description="Spotify AB")
    await session.execute(text("UPDATE transactions SET is_business = true WHERE id = ANY(:ids)"), {"ids": [hit, last_year, other_text]})
    res = await client.get(f"/rules/{rule_id}")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["rule"]["id"] == str(rule_id)
    assert [m["id"] for m in data["matches"]] == [str(hit)]
    assert set(data["matches"][0]) == {"id", "date", "description", "amount", "currency", "journal_entry_id"}

  async def test_alias_patterns_are_sanitised_and_deduped_case_insensitively(self) -> None:
    # The match needles: letters, digits, space, dot and dash only, so no alias reshapes the filter.
    assert alias_patterns({"counterparty_name": "google cloud emea", "counterparty_aliases": ["GOOGLE CLOUD EMEA"]}) == ["google cloud emea"]
    assert alias_patterns({"counterparty_name": "Restaurang (Bageriet), %_x", "counterparty_aliases": ["booking.com", "a", "Café  Ö-ström"]}) == [
      "Restaurang Bageriet x",
      "booking.com",
      "Café Ö-ström",
    ]


class TestPatchRule:
  async def test_rejects_an_unknown_mode(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.patch(f"/rules/{uuid4()}", json={"mode": "sideways"})).status_code == 400

  async def test_refuses_the_auto_step_until_the_autopilot_tier_exists(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.patch(f"/rules/{uuid4()}", json={"mode": "auto"})
    assert res.status_code == 400
    assert "autopiloten" in res.json()["error"].lower()

  async def test_pauses_a_rule(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    rule_id = await rule(session, company, user)
    res = await client.patch(f"/rules/{rule_id}", json={"mode": "paused"})
    assert res.status_code == 200
    assert res.json()["data"]["mode"] == "paused"
    # The BEFORE trigger keeps is_active in step.
    assert (await session.execute(text("SELECT is_active FROM categorization_templates WHERE id = :id"), {"id": rule_id})).scalar_one() is False

  async def test_returns_404_when_the_rule_is_not_the_companys(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.patch(f"/rules/{uuid4()}", json={"mode": "propose"})).status_code == 404
