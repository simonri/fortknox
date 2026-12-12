"""Port of src/app/api/rules/__tests__/route.test.ts (14 cases): the Regler list with the one-click switch, one rule
with this year's matches and its track record, and the PATCH that moves a rule on the ladder or sets always_review,
against real categorization_templates, transactions, company_settings and suggestion_log rows. Plus model.ts
aliasPatterns, which the match query is built from."""

import json
from datetime import UTC, date, datetime
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping import rules_endpoints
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


async def set_direct_booking(session: AsyncSession, user: User, company: UUID, *, enabled: bool) -> None:
  await session.execute(
    text("""
      INSERT INTO company_settings (user_id, company_id, direct_booking_enabled) VALUES (:u, :c, :e)
      ON CONFLICT (company_id) DO UPDATE SET direct_booking_enabled = :e
    """),
    {"u": user.id, "c": company, "e": enabled},
  )


async def decision(session: AsyncSession, company: UUID, user: User, suggestion: dict[str, object], outcome: str = "accepted") -> None:
  """A decided bank line's receipt with the suggestion first."""
  tx = await insert_transaction(session, company, user.id)
  await session.execute(
    text("""
      INSERT INTO suggestion_log (company_id, kind, transaction_id, suggestions, acted_on, final, outcome, actor_type, resolved_by)
      VALUES (:c, 'bank_line', :tx, CAST(:s AS jsonb), CASE WHEN CAST(:o AS text) = 'accepted' THEN 0 END,
              CASE WHEN CAST(:o AS text) <> 'dismissed' THEN CAST('{}' AS jsonb) END, :o, 'user', :u)
    """),
    {"c": company, "tx": tx, "s": json.dumps([suggestion]), "o": outcome, "u": user.id},
  )


class TestListRules:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/rules")).status_code == 401

  async def test_lists_the_company_rules_most_used_first_with_the_one_click_switch_they_are_read_under(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    rare = await rule(session, company, user, occurrence_count=2, name="spotify")
    common = await rule(session, company, user, occurrence_count=14)
    await set_direct_booking(session, user, company, enabled=False)
    res = await client.get("/rules")
    assert res.status_code == 200
    body = res.json()
    data = body["data"]
    assert [r["id"] for r in data] == [str(common), str(rare)]
    assert data[0]["mode"] == "propose"
    assert data[0]["always_review"] is False
    assert data[0]["counterparty_aliases"] == ["GOOGLE CLOUD EMEA"]
    assert "is_active" not in data[0]
    assert body["direct_booking"] == {"enabled": False}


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

  async def test_returns_the_rules_track_record_from_the_decision_receipts(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    rule_id = await rule(session, company, user)
    await session.execute(text("UPDATE categorization_templates SET debit_account = '6541' WHERE id = :id"), {"id": rule_id})
    await decision(session, company, user, {"source_id": f"counterparty:{rule_id}", "matches_final": True, "evidence": {"template_version": 2}})
    await decision(session, company, user, {"source_id": f"counterparty:{rule_id}", "matches_final": False, "evidence": {"template_version": 1}})
    res = await client.get(f"/rules/{rule_id}")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["track_record"] == {"decided": 2, "as_proposed": 1, "version": 2, "current": {"decided": 1, "as_proposed": 1}, "capped": False}
    # No company_settings row: the column's default, on.
    assert data["direct_booking"] == {"enabled": True}

  async def test_still_returns_the_rule_when_its_track_record_cannot_be_read(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def failing_read(session: AsyncSession, *_args: object) -> object:
      # A failed statement, as a timeout would be: the read's savepoint keeps the request's transaction usable.
      await session.execute(text("SELECT 1 / 0"))
      raise AssertionError("unreachable")

    monkeypatch.setattr(rules_endpoints, "read_rule_track_record", failing_read)
    rule_id = await rule(session, company, user)
    res = await client.get(f"/rules/{rule_id}")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["rule"]["id"] == str(rule_id)
    assert data["track_record"] is None

  async def test_alias_patterns_are_sanitised_and_deduped_case_insensitively(self) -> None:
    # The match needles: letters, digits, space, dot and dash only, so no alias reshapes the filter.
    assert alias_patterns({"counterparty_name": "google cloud emea", "counterparty_aliases": ["GOOGLE CLOUD EMEA"]}) == ["google cloud emea"]
    assert alias_patterns({"counterparty_name": "Restaurang (Bageriet), %_x", "counterparty_aliases": ["booking.com", "a", "Café  Ö-ström"]}) == [
      "Restaurang Bageriet x",
      "booking.com",
      "Café Ö-ström",
    ]


class TestPatchRule:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PATCH", f"/rules/{uuid4()}", json={"always_review": True})).status_code == 401

  async def test_rejects_a_body_that_changes_nothing_or_an_always_review_that_is_not_a_boolean(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.patch(f"/rules/{uuid4()}", json={})).status_code == 400
    assert (await client.patch(f"/rules/{uuid4()}", json={"always_review": "yes"})).status_code == 400
    assert (await client.patch(f"/rules/{uuid4()}", json={"always_review": True, "extra": 1})).status_code == 400

  async def test_sets_a_rule_to_always_ask_for_a_review_scoped_to_the_company_and_nothing_else(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    rule_id = await rule(session, company, user)
    other = await make_company(session, user, name="Annat AB", active=False)
    foreign = await rule(session, other, user)
    res = await client.patch(f"/rules/{rule_id}", json={"always_review": True})
    assert res.status_code == 200
    assert res.json()["data"]["always_review"] is True
    assert res.json()["data"]["mode"] == "propose"
    rows = (await session.execute(text("SELECT id, always_review, mode FROM categorization_templates WHERE id = ANY(:ids)"), {"ids": [rule_id, foreign]})).all()
    assert {r[0]: (r[1], r[2]) for r in rows} == {rule_id: (True, "propose"), foreign: (False, "propose")}

  async def test_lets_a_rule_book_with_one_click_again(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    rule_id = await rule(session, company, user)
    await session.execute(text("UPDATE categorization_templates SET always_review = true WHERE id = :id"), {"id": rule_id})
    res = await client.patch(f"/rules/{rule_id}", json={"always_review": False})
    assert res.status_code == 200
    assert res.json()["data"]["always_review"] is False

  async def test_returns_404_when_the_rule_to_set_is_not_the_companys(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.patch(f"/rules/{uuid4()}", json={"always_review": True})).status_code == 404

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
