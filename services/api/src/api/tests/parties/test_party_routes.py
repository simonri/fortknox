"""Ports of the party decision and alias route tests:

- src/app/api/parties/__tests__/route.test.ts, the decide/merge/promote cases (12 of 21; the register, dossier and
  suggest cases come with their routes in parties.api.02/.03)
- src/app/api/parties/aliases/__tests__/route.test.ts (5: who may correct an alias, and the rename)
- src/app/api/parties/__tests__/counterparts.test.ts, the aliases cases (4 of 10; the list and resolver run cases
  come with their routes)

The TS mocked the RPCs and asserted the arguments they were called with; here the ported RPCs run, so each case pins
what the call did to the rows.
"""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.fixtures.pg import insert_company
from api.tests.parties.conftest import anonymous, as_viewer, insert_party, insert_row, row
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def decisions(session: AsyncSession, party: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM party_decisions WHERE party_id = :p ORDER BY created_at, id"), {"p": party})
  return [dict(r) for r in rows.mappings()]


class TestDecide:
  async def test_rejects_an_empty_id_list_and_an_unknown_kind(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post("/parties/decide", json={"partyIds": [], "kind": "confirm"})).status_code == 400
    assert (await client.post("/parties/decide", json={"partyIds": [str(uuid4())], "kind": "merge"})).status_code == 400

  async def test_calls_decide_parties_with_the_caller_identity_and_returns_the_count(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    party = await insert_party(session, company, user.id, status="suggested", suggested_reason='{"why": "bank"}')
    other = await insert_party(session, company, user.id, display_name="Loopia", status="suggested")
    res = await client.post("/parties/decide", json={"partyIds": [str(party), str(other)], "kind": "confirm", "note": "from queue"})
    assert res.status_code == 200
    assert res.json()["data"] == {"count": 2, "kind": "confirm"}
    stored = await row(session, "parties", party)
    assert (stored["status"], stored["suggested_reason"]) == ("confirmed", None)
    [logged] = await decisions(session, party)
    assert (logged["kind"], logged["user_id"], logged["company_id"], logged["note"]) == ("confirm", user.id, company, "from queue")
    assert logged["before"] == {"status": "suggested", "suggested_reason": {"why": "bank"}}


class TestDecideUndo:
  async def test_reverses_the_latest_decisions_for_the_given_parties(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    party = await insert_party(session, company, user.id, status="suggested")
    assert (await client.post("/parties/decide", json={"partyIds": [str(party)], "kind": "dismiss"})).json()["data"]["count"] == 1
    assert (await row(session, "parties", party))["archived_at"] is not None
    res = await client.post("/parties/decide/undo", json={"partyIds": [str(party)]})
    assert res.status_code == 200
    assert res.json()["data"] == {"count": 1}
    assert (await row(session, "parties", party))["archived_at"] is None
    # One test transaction: both rows carry the same now(), so compare without order.
    assert sorted(d["kind"] for d in await decisions(session, party)) == ["dismiss", "undo"]


class TestMerge:
  async def test_rejects_a_survivor_listed_among_the_merged_ids(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    party = await insert_party(session, company, user.id)
    res = await client.post("/parties/merge", json={"survivorId": str(party), "mergedIds": [str(party)]})
    assert res.status_code == 400
    assert await decisions(session, party) == []

  async def test_maps_a_foreign_or_merged_party_to_404(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    other = await insert_party(session, company, user.id)
    res = await client.post("/parties/merge", json={"survivorId": str(uuid4()), "mergedIds": [str(other)]})
    assert res.status_code == 404

  async def test_returns_the_decision_id_for_undo(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    party = await insert_party(session, company, user.id, alias_keys=["webhallen"])
    other = await insert_party(session, company, user.id, display_name="Webhallen Oktober", alias_keys=["webhallen oktober"], org_number="5566778899")
    res = await client.post("/parties/merge", json={"survivorId": str(party), "mergedIds": [str(other)], "note": "same supplier"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert {k: data[k] for k in ("survivorId", "mergedIds")} == {"survivorId": str(party), "mergedIds": [str(other)]}
    [logged] = await decisions(session, party)
    assert (str(logged["id"]), logged["kind"], logged["note"]) == (data["decisionId"], "merge", "same supplier")
    survivor, merged = await row(session, "parties", party), await row(session, "parties", other)
    assert sorted(survivor["alias_keys"]) == ["webhallen", "webhallen oktober"]
    assert survivor["org_number"] == "5566778899"
    assert merged["merged_into"] == party and merged["archived_at"] is not None


class TestMergeUndo:
  async def test_validates_the_decision_id(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post("/parties/merge/undo", json={"decisionId": "x"})).status_code == 400

  async def test_restores_the_merged_parties(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    party = await insert_party(session, company, user.id, alias_keys=["a"])
    one = await insert_party(session, company, user.id, display_name="A1", alias_keys=["b"])
    two = await insert_party(session, company, user.id, display_name="A2", org_number="5566778899")
    decision = (await client.post("/parties/merge", json={"survivorId": str(party), "mergedIds": [str(one), str(two)]})).json()["data"]["decisionId"]
    res = await client.post("/parties/merge/undo", json={"decisionId": decision})
    assert res.status_code == 200
    assert res.json()["data"] == {"restored": 2}
    for merged in (one, two):
      stored = await row(session, "parties", merged)
      assert (stored["merged_into"], stored["archived_at"]) == (None, None)
    survivor = await row(session, "parties", party)
    assert (survivor["alias_keys"], survivor["org_number"]) == (["a"], None)
    assert sorted(d["kind"] for d in await decisions(session, party)) == ["merge", "split"]
    # A second undo of the same merge is refused (22023), not a 404.
    assert (await client.post("/parties/merge/undo", json={"decisionId": decision})).status_code == 500


class TestPromote:
  async def test_rejects_an_item_without_roles(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    party = await insert_party(session, company, user.id, status="suggested")
    res = await client.post("/parties/promote", json={"items": [{"partyId": str(party), "roles": []}]})
    assert res.status_code == 400
    assert await decisions(session, party) == []

  async def test_maps_a_foreign_or_archived_party_to_404(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    archived = await insert_party(session, company, user.id)
    await session.execute(text("UPDATE parties SET archived_at = now() WHERE id = :id"), {"id": archived})
    res = await client.post("/parties/promote", json={"items": [{"partyId": str(archived), "roles": ["supplier"]}]})
    assert res.status_code == 404

  async def test_calls_promote_parties_with_snake_case_items_and_returns_the_counts(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    party = await insert_party(session, company, user.id, status="suggested", org_number="5566778899")
    other = await insert_party(session, company, user.id, display_name="Anna Andersson", kind="person", status="suggested")
    await insert_row(
      session, "party_identities", {"party_id": party, "company_id": company, "user_id": user.id, "scheme": "bankgiro", "value": "53170900", "source": "bank"}
    )
    res = await client.post(
      "/parties/promote", json={"items": [{"partyId": str(party), "roles": ["supplier"]}, {"partyId": str(other), "roles": ["customer"]}]}
    )
    assert res.status_code == 200
    assert res.json()["data"] == {"parties": 2, "suppliers": 1, "customers": 1}
    supplier = dict(
      (await session.execute(text("SELECT name, supplier_type, org_number, bankgiro FROM suppliers WHERE party_id = :p"), {"p": party})).mappings().one()
    )
    assert supplier == {"name": "Webhallen", "supplier_type": "swedish_business", "org_number": "5566778899", "bankgiro": "5317-0900"}
    customer_type = (await session.execute(text("SELECT customer_type FROM customers WHERE party_id = :p"), {"p": other})).scalar_one()
    assert customer_type == "individual"
    assert (await row(session, "parties", party))["status"] == "confirmed"


class TestPromoteUndo:
  async def test_reverses_promotions_for_the_given_parties(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    party = await insert_party(session, company, user.id, status="suggested")
    other = await insert_party(session, company, user.id, display_name="Loopia", status="suggested")
    await client.post("/parties/promote", json={"items": [{"partyId": str(party), "roles": ["supplier"]}, {"partyId": str(other), "roles": ["customer"]}]})
    res = await client.post("/parties/promote/undo", json={"partyIds": [str(party), str(other)]})
    assert res.status_code == 200
    assert res.json()["data"] == {"count": 2}
    assert (await row(session, "parties", party))["status"] == "suggested"
    archived = (await session.execute(text("SELECT archived_at IS NOT NULL FROM suppliers WHERE party_id = :p"), {"p": party})).scalar_one()
    assert archived is True


async def live_alias(session: AsyncSession, company: UUID, **values: Any) -> UUID:
  return await insert_row(
    session,
    "counterparty_aliases",
    {"company_id": company, "source": "model", "confidence": 0.8, "band": "link", "kind": "merchant", **values},
  )


class TestAliases:
  async def test_validates_the_body(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post("/parties/aliases", json={"aliasKeys": [], "action": "rename", "name": "X"})).status_code == 400
    assert (await client.post("/parties/aliases", json={"aliasKeys": ["k"], "action": "rename"})).status_code == 400

  async def test_is_404_when_no_live_alias_carries_the_keys(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post("/parties/aliases", json={"aliasKeys": ["nope"], "action": "not_same"})).status_code == 404

  async def test_supersedes_the_live_rows_with_the_outcome_and_writes_the_persons_answer(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    alias = await live_alias(session, company, alias_key="hotel hansson", sample_text="HOTEL HANSSON", display_name="Hotel at Booking.com", country="SE")
    party = await insert_party(session, company, user.id, display_name="Hotel Hansson")
    res = await client.post("/parties/aliases", json={"aliasKeys": ["hotel hansson"], "action": "rename", "name": "Hotel Hansson"})
    assert res.status_code == 200
    assert res.json()["data"] == {"updated": 1, "partyId": str(party)}
    old = await row(session, "counterparty_aliases", alias)
    assert old["human_outcome"] == "disagree" and old["superseded_at"] is not None
    answer = dict(
      (await session.execute(text("SELECT * FROM counterparty_aliases WHERE alias_key = 'hotel hansson' AND superseded_at IS NULL"))).mappings().one()
    )
    assert {k: answer[k] for k in ("display_name", "party_id", "source", "band", "user_id", "verified")} == {
      "display_name": "Hotel Hansson",
      "party_id": party,
      "source": "person",
      "band": "link",
      "user_id": user.id,
      "verified": True,
    }
    assert answer["confidence"] == 1

  async def test_records_not_the_same_as_a_nil_row(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await live_alias(session, company, alias_key="x", sample_text="X", display_name="Wrong", what="stuff")
    res = await client.post("/parties/aliases", json={"aliasKeys": ["x"], "action": "not_same"})
    assert res.status_code == 200
    answer = dict((await session.execute(text("SELECT * FROM counterparty_aliases WHERE alias_key = 'x' AND superseded_at IS NULL"))).mappings().one())
    assert {k: answer[k] for k in ("display_name", "band", "kind", "what", "source")} == {
      "display_name": None,
      "band": "nil",
      "kind": "unsure",
      "what": None,
      "source": "person",
    }


class TestCrossTenant:
  """PLAN 4.2: the RPCs filter on the caller's company, so another company's parties are out of reach."""

  async def other_party(self, session: AsyncSession, user: User) -> UUID:
    other_company = await insert_company(session, user.id, name="Other AB")
    return await insert_party(session, other_company, user.id, status="suggested")

  async def test_decide_and_promote_leave_another_companys_party_alone(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    foreign = await self.other_party(session, user)
    assert (await client.post("/parties/decide", json={"partyIds": [str(foreign)], "kind": "confirm"})).json()["data"]["count"] == 0
    assert (await client.post("/parties/promote", json={"items": [{"partyId": str(foreign), "roles": ["supplier"]}]})).status_code == 404
    assert (await row(session, "parties", foreign))["status"] == "suggested"

  async def test_merge_refuses_another_companys_survivor_or_merged_party(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    foreign = await self.other_party(session, user)
    own = await insert_party(session, company, user.id)
    assert (await client.post("/parties/merge", json={"survivorId": str(foreign), "mergedIds": [str(own)]})).status_code == 404
    assert (await client.post("/parties/merge", json={"survivorId": str(own), "mergedIds": [str(foreign)]})).status_code == 404
    assert (await row(session, "parties", foreign))["merged_into"] is None

  async def test_aliases_and_the_counterpart_list_never_reach_another_companys_alias_rows(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    other_company = await insert_company(session, user.id, name="Other AB")
    alias = await insert_row(
      session,
      "counterparty_aliases",
      {
        "company_id": other_company,
        "alias_key": "hotel hansson",
        "sample_text": "HOTEL HANSSON",
        "display_name": "Hansson",
        "kind": "merchant",
        "source": "model",
        "confidence": 0.85,
        "band": "link",
      },
    )
    res = await client.post("/parties/aliases", json={"aliasKeys": ["hotel hansson"], "action": "not_same"})
    assert res.status_code == 404
    stored = await row(session, "counterparty_aliases", alias)
    assert (stored["superseded_at"], stored["display_name"]) == (None, "Hansson")
    listed = (await client.get("/parties/list?period=all")).json()["data"]
    assert listed["rows"] == [] and listed["counts"]["total"] == 0


class TestAliasWriteGate:
  """The write policies on counterparty_aliases checked membership only, so the route's require_write is what keeps a
  viewer out."""

  NOT_SAME: dict[str, Any] = {"aliasKeys": ["kortkop webhallen"], "action": "not_same"}

  async def live(self, session: AsyncSession, company: UUID) -> UUID:
    return await insert_row(
      session,
      "counterparty_aliases",
      {
        "company_id": company,
        "alias_key": "kortkop webhallen",
        "sample_text": "KORTKOP WEBHALLEN",
        "display_name": "Webhalen",
        "kind": "merchant",
        "country": "SE",
        "what": "elektronik",
        "source": "model",
        "confidence": 0.9,
        "band": "link",
      },
    )

  async def aliases(self, session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
    rows = await session.execute(text("SELECT * FROM counterparty_aliases WHERE company_id = :c ORDER BY superseded_at NULLS LAST"), {"c": company})
    return [dict(r) for r in rows.mappings()]

  async def test_answers_401_without_a_session(self, app: FastAPI, session: AsyncSession, company: UUID) -> None:
    await self.live(session, company)
    assert (await anonymous(app, "POST", "/parties/aliases", json=self.NOT_SAME)).status_code == 401
    assert len(await self.aliases(session, company)) == 1

  async def test_answers_403_to_a_viewer_and_writes_nothing(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await self.live(session, company)
    await as_viewer(session, company, user)
    assert (await client.post("/parties/aliases", json=self.NOT_SAME)).status_code == 403
    [only] = await self.aliases(session, company)
    assert only["superseded_at"] is None

  async def test_answers_400_to_a_rename_without_a_name(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post("/parties/aliases", json={"aliasKeys": ["kortkop webhallen"], "action": "rename"})).status_code == 400

  async def test_answers_404_when_no_live_alias_carries_the_keys(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    assert (await client.post("/parties/aliases", json={"aliasKeys": ["okand"], "action": "not_same"})).status_code == 404
    assert await self.aliases(session, company) == []

  async def test_lets_a_member_rename_supersedes_the_live_row_and_records_the_answer(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await session.execute(text("UPDATE company_members SET role = 'member' WHERE company_id = :c AND user_id = :u"), {"c": company, "u": user.id})
    old = await self.live(session, company)
    party = await insert_party(session, company, user.id, display_name="Webhallen")
    res = await client.post("/parties/aliases", json={"aliasKeys": ["kortkop webhallen"], "action": "rename", "name": "Webhallen"})
    assert res.status_code == 200
    assert res.json()["data"] == {"updated": 1, "partyId": str(party)}
    superseded, answer = await self.aliases(session, company)
    assert (superseded["id"], superseded["human_outcome"]) == (old, "disagree")
    assert (answer["user_id"], answer["alias_key"], answer["party_id"], answer["display_name"]) == (user.id, "kortkop webhallen", party, "Webhallen")
    assert (answer["source"], float(answer["confidence"]), answer["band"], answer["verified"]) == ("person", 1.0, "link", True)
