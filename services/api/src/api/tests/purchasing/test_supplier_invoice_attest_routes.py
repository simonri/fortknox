"""Ports of the attest doors' suites under src/app/api/supplier-invoices: attest-policy/__tests__/route.test.ts (7),
attest-policy/__tests__/substitutes.test.ts (5), [id]/attestations/__tests__/route.test.ts (3) and
[id]/reject/__tests__/route.test.ts (4).

The TS doors mocked the attest service and the settings view; here they run against rows, so the refusals and the views
are the real ones. The state and view cases below the ported ones cover what the TS checked in its components.
"""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.common.dates import add_days_iso, today_iso_stockholm
from api.models.user import User
from api.supplier_invoices.attest_service import approve_supplier_invoice, reject_supplier_invoice
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.attest_fakes import AttestCompany, Told, make_attest_company, recorded_decisions
from api.tests.purchasing.conftest import set_role
from api.tests.purchasing.si_fakes import put, rows
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

POLICY = "/supplier-invoices/attest-policy"
MAIL = f"{POLICY}/mail"
SUBSTITUTES = f"{POLICY}/substitutes"


@pytest_asyncio.fixture
async def books(session: AsyncSession, company: UUID, user: User, other_user: User) -> AttestCompany:
  return await make_attest_company(session, company, user, other_user)


@pytest.fixture(autouse=True)
def told(monkeypatch: pytest.MonkeyPatch) -> Any:
  with recorded_decisions(monkeypatch) as decisions:
    yield decisions


def body(books: AttestCompany, **over: Any) -> dict[str, Any]:
  return {"enabled": True, "threshold_amount": 5000, "mode": "any", "attesters": [books.bo], "preparer_may_attest": False, **over}


async def policies(books: AttestCompany) -> list[dict[str, Any]]:
  return await rows(books.session, "SELECT enabled, threshold_amount, two_step_from_sek FROM company_attest_policies WHERE company_id = :c", c=books.id)


class TestAttestPolicy:
  async def test_answers_401_without_a_session(self, app: FastAPI) -> None:
    for method, path in (("GET", POLICY), ("PUT", POLICY), ("PUT", MAIL), ("POST", SUBSTITUTES), ("DELETE", f"{SUBSTITUTES}/{uuid4()}")):
      assert (await anonymous(app, method, path)).status_code == 401, (method, path)

  async def test_get_answers_the_settings_view_for_the_signed_in_user(self, client: httpx.AsyncClient, books: AttestCompany) -> None:
    vera = await books.member("viewer", name=" Vera ")
    ivar = await books.member("invoicer")
    await books.policy([books.bo], threshold_amount=5000)
    await books.limit(books.bo, 7000)
    res = await client.get(POLICY)
    assert res.status_code == 200, res.text
    view = res.json()["data"]
    assert set(view) == {
      "policy", "candidates", "limits", "projects", "substitutes", "user_id", "can_edit", "mail_enabled", "accounting_method",
    }  # fmt: skip
    policy = view["policy"]
    assert (policy["enabled"], policy["threshold_amount"], policy["mode"], policy["attesters"]) == (True, 5000, "any", [books.bo])
    candidates = {c["user_id"]: c for c in view["candidates"]}
    assert set(candidates) == {books.anna, books.bo, books.cilla, vera}
    assert ivar not in candidates
    assert (candidates[vera]["name"], candidates[vera]["role"]) == ("Vera", "viewer")
    assert candidates[books.bo]["email"]
    assert view["limits"] == {books.bo: 7000}
    assert (view["substitutes"], view["user_id"], view["can_edit"], view["mail_enabled"], view["accounting_method"]) == ([], books.anna, True, True, "accrual")

    await set_role(books.session, books.id, UUID(books.anna), "member")
    assert (await client.get(POLICY)).json()["data"]["can_edit"] is False

  async def test_put_is_for_owners_and_admins(self, client: httpx.AsyncClient, books: AttestCompany) -> None:
    await set_role(books.session, books.id, UUID(books.anna), "member")
    assert (await client.put(POLICY, json=body(books))).status_code == 403
    assert await policies(books) == []

  async def test_put_answers_400_for_an_invalid_body(self, client: httpx.AsyncClient, books: AttestCompany) -> None:
    assert (await client.put(POLICY, json=body(books, mode="some", attesters=["not-a-uuid"]))).status_code == 400
    assert await policies(books) == []

  async def test_put_maps_a_refusal_of_the_rules_and_saves_and_answers_the_fresh_view(self, client: httpx.AsyncClient, books: AttestCompany) -> None:
    refused = await client.put(POLICY, json=body(books, attesters=[]))
    assert refused.status_code == 400
    assert refused.json()["error"]["code"] == "ATTEST_POLICY_NO_ATTESTERS"
    saved = await client.put(POLICY, json=body(books))
    assert saved.status_code == 200, saved.text
    assert saved.json()["data"] == (await client.get(POLICY)).json()["data"]
    assert saved.json()["data"]["policy"]["attesters"] == [books.bo]
    assert await policies(books) == [{"enabled": True, "threshold_amount": 5000, "two_step_from_sek": None}]

  async def test_put_takes_the_levels(self, client: httpx.AsyncClient, books: AttestCompany) -> None:
    levels = body(
      books,
      attesters=[books.anna, books.bo],
      two_step_from_sek=100000,
      limits=[{"user_id": books.anna, "max_amount_sek": 50000}, {"user_id": books.bo, "max_amount_sek": None}],
    )
    for bad in (
      {**levels, "limits": [{"user_id": books.anna, "max_amount_sek": 0}]},
      # Rounds to 0 kr: refused here, not by the database's check.
      {**levels, "limits": [{"user_id": books.anna, "max_amount_sek": 0.001}]},
      {**levels, "limits": [{"user_id": books.anna, "max_amount_sek": -5}]},
      {**levels, "limits": [{"user_id": "anna", "max_amount_sek": 5}]},
      {**levels, "two_step_from_sek": -1},
      {**levels, "two_step_from_sek": "100000"},
    ):
      assert (await client.put(POLICY, json=bad)).status_code == 400, bad
    assert await policies(books) == []

    refused = await client.put(POLICY, json={**levels, "attesters": [books.anna]})
    assert (refused.status_code, refused.json()["error"]["code"]) == (400, "ATTEST_POLICY_TWO_STEP_NEEDS_TWO")

    saved = await client.put(POLICY, json=levels)
    assert saved.status_code == 200, saved.text
    assert saved.json()["data"]["limits"] == {books.anna: 50000, books.bo: None}
    assert await policies(books) == [{"enabled": True, "threshold_amount": 5000, "two_step_from_sek": 100000}]

  async def test_mail_any_member_switches_their_own_attest_mail_with_a_boolean_only(self, client: httpx.AsyncClient, books: AttestCompany) -> None:
    await set_role(books.session, books.id, UUID(books.anna), "viewer")
    assert (await client.put(MAIL, json={"enabled": "yes"})).status_code == 400
    assert (await client.put(MAIL, json={"enabled": True, "user_id": books.bo})).status_code == 400
    for enabled in (False, True, False):
      res = await client.put(MAIL, json={"enabled": enabled})
      assert (res.status_code, res.json()["data"]) == (200, {"enabled": enabled})
      assert (await client.get(POLICY)).json()["data"]["mail_enabled"] is enabled
    stored = await rows(books.session, "SELECT user_id, attest_request_email_enabled AS on FROM notification_settings")
    assert [(str(row["user_id"]), row["on"]) for row in stored] == [(books.anna, False)]


def period(starts: int = 0, ends: int = 14) -> dict[str, str]:
  today = today_iso_stockholm()
  return {"starts_on": add_days_iso(today, starts), "ends_on": add_days_iso(today, ends)}


async def substitutes(books: AttestCompany) -> list[dict[str, Any]]:
  return await rows(books.session, "SELECT id, user_id, substitute_user_id, created_by FROM company_attest_substitutes WHERE company_id = :c", c=books.id)


class TestSubstitutes:
  async def test_answers_400_for_oneself_a_reversed_period_one_over_a_year_or_a_past_one(self, client: httpx.AsyncClient, books: AttestCompany) -> None:
    await books.policy()
    good = {"user_id": books.anna, "substitute_user_id": books.bo, **period()}
    for bad in (
      {**good, "substitute_user_id": books.anna},
      {**good, **period(5, 2)},
      {**good, **period(0, 400)},
      {**good, "starts_on": "21/12"},
      {**good, **period(-9, -2)},
    ):
      assert (await client.post(SUBSTITUTES, json=bad)).status_code == 400, bad
    assert await substitutes(books) == []

  async def test_adds_as_the_signed_in_member_and_answers_the_fresh_view(self, client: httpx.AsyncClient, books: AttestCompany) -> None:
    await set_role(books.session, books.id, UUID(books.anna), "member")
    named = {"user_id": books.anna, "substitute_user_id": books.bo, **period(3, 9)}
    without_rules = await client.post(SUBSTITUTES, json=named)
    assert (without_rules.status_code, without_rules.json()["error"]["code"]) == (409, "ATTEST_SUBSTITUTE_NO_POLICY")

    await books.policy()
    res = await client.post(SUBSTITUTES, json=named)
    assert res.status_code == 200, res.text
    [row] = await substitutes(books)
    assert str(row["created_by"]) == books.anna
    assert res.json()["data"]["substitutes"] == [{"id": str(row["id"]), **named, "active": False}]
    assert res.json()["data"]["can_edit"] is False
    running = await client.post(SUBSTITUTES, json={**named, **period()})
    assert [s["active"] for s in running.json()["data"]["substitutes"]] == [True, False]

  async def test_maps_the_services_refusals(self, client: httpx.AsyncClient, books: AttestCompany) -> None:
    await books.policy()
    stranger = str(uuid4())
    not_member = await client.post(SUBSTITUTES, json={"user_id": books.bo, "substitute_user_id": stranger, **period()})
    assert (not_member.status_code, not_member.json()["error"]["code"]) == (400, "ATTEST_SUBSTITUTE_NOT_MEMBER")
    assert not_member.json()["error"]["details"] == {"user_ids": [stranger]}
    # An owner names one for anyone, anyone else only their own.
    assert (await client.post(SUBSTITUTES, json={"user_id": books.bo, "substitute_user_id": books.cilla, **period()})).status_code == 200
    await set_role(books.session, books.id, UUID(books.anna), "member")
    other = await client.post(SUBSTITUTES, json={"user_id": books.bo, "substitute_user_id": books.anna, **period()})
    assert (other.status_code, other.json()["error"]["message"]) == (
      403,
      "Du kan bara välja ersättare för dig själv. Ägare och administratörer väljer för andra.",
    )
    [row] = await substitutes(books)
    assert (await client.delete(f"{SUBSTITUTES}/{row['id']}")).status_code == 403
    assert len(await substitutes(books)) == 1

  async def test_delete_answers_404_for_an_unknown_or_malformed_id_and_removes_one(self, client: httpx.AsyncClient, books: AttestCompany) -> None:
    await books.policy()
    for unknown in ("nope", str(uuid4())):
      res = await client.delete(f"{SUBSTITUTES}/{unknown}")
      assert (res.status_code, res.json()["error"]["code"]) == (404, "ATTEST_SUBSTITUTE_NOT_FOUND")
    await client.post(SUBSTITUTES, json={"user_id": books.anna, "substitute_user_id": books.bo, **period()})
    [row] = await substitutes(books)
    # Anyone removes their own.
    await set_role(books.session, books.id, UUID(books.anna), "viewer")
    res = await client.delete(f"{SUBSTITUTES}/{row['id']}")
    assert res.status_code == 200, res.text
    assert res.json()["data"]["substitutes"] == []
    assert await substitutes(books) == []


def state_url(invoice: str) -> str:
  return f"/supplier-invoices/{invoice}/attestations"


class TestAttestations:
  async def test_answers_401_without_a_session(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", state_url(str(uuid4())))).status_code == 401

  async def test_answers_404_si_not_found(self, client: httpx.AsyncClient, books: AttestCompany) -> None:
    res = await client.get(state_url(str(uuid4())))
    assert (res.status_code, res.json()["error"]["code"]) == (404, "SI_NOT_FOUND")

  async def test_answers_the_state_for_the_signed_in_user(self, client: httpx.AsyncClient, books: AttestCompany) -> None:
    await books.policy(mode="all")
    await books.limit(books.bo, 20000)
    invoice = await books.invoice()
    res = await client.get(state_url(invoice))
    assert res.status_code == 200, res.text
    state = res.json()["data"]
    assert (state["supplier_invoice_id"], state["required"], state["satisfied"], state["blocked"]) == (invoice, True, False, False)
    assert state["policy"] == {"enabled": True, "mode": "all", "threshold_amount": None, "preparer_may_attest": False, "two_step_from_sek": None}
    assert state["viewer"] == {"may_approve": True, "may_reject": True, "reason": None}
    assert [(p["name"], p["limit_sek"], p["stands_in_for"]) for p in state["remaining"]] == [("Anna", None, None), ("Bo", 20000, None)]
    assert (state["amount_sek"], state["approvals_needed"], state["approved"], state["approved_by"], state["pre_attest"]) == (10000, 2, [], None, [])

    assert (await approve_supplier_invoice(books.ctx(books.anna), invoice, source="app")).ok
    state = (await client.get(state_url(invoice))).json()["data"]
    assert [p["name"] for p in state["approved"]] == ["Anna"]
    assert [p["name"] for p in state["remaining"]] == ["Bo"]
    assert state["viewer"] == {"may_approve": False, "may_reject": True, "reason": "already_given"}

    assert (await reject_supplier_invoice(books.ctx(books.bo), invoice, comment="Fel belopp", source="app")).ok
    state = (await client.get(state_url(invoice))).json()["data"]
    assert (state["latest_rejection"]["user"]["name"], state["latest_rejection"]["comment"]) == ("Bo", "Fel belopp")
    assert [(a["user"]["name"], a["decision"]) for a in state["attestations"]] == [("Anna", "approved"), ("Bo", "rejected")]
    assert state["approved"] == []

    for attester in (books.anna, books.bo):
      assert (await approve_supplier_invoice(books.ctx(attester), invoice, source="app")).ok
    state = (await client.get(state_url(invoice))).json()["data"]
    assert (state["satisfied"], state["remaining"], state["approvals_needed"], state["stage"]) == (True, [], 0, None)
    assert state["approved_by"]["name"] == "Bo"
    assert state["approved_at"]
    assert state["viewer"] == {"may_approve": False, "may_reject": False, "reason": "already_approved"}

  async def test_shows_the_forattest_and_the_substitute(self, client: httpx.AsyncClient, books: AttestCompany) -> None:
    await books.policy([books.bo], pre_attesters=[books.cilla], preparer_may_attest=True)
    today = today_iso_stockholm()
    await put(
      books.session,
      "company_attest_substitutes",
      {"company_id": books.id, "user_id": books.cilla, "substitute_user_id": books.anna, "starts_on": today, "ends_on": today, "created_by": books.anna},
    )
    invoice = await books.invoice(registrant=books.bo)
    state = (await client.get(state_url(invoice))).json()["data"]
    assert state["stage"] == "pre"
    [group] = state["pre_attest"]
    assert (group["project"], group["done"]) == (None, False)
    assert books.cilla in [p["user_id"] for p in group["attesters"]]
    assert state["acts_for"]["name"] == "Cilla"
    assert state["viewer"]["acts_for"] == books.cilla


class TestReject:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", f"/supplier-invoices/{uuid4()}/reject")).status_code == 401

  async def test_returns_400_for_a_comment_that_is_too_long_or_an_unknown_field(self, client: httpx.AsyncClient, books: AttestCompany) -> None:
    invoice = await books.invoice()
    for bad in ({"comment": "x" * 1001}, {"reason": "x"}):
      assert (await client.post(f"/supplier-invoices/{invoice}/reject", json=bad)).status_code == 400
    assert await rows(books.session, "SELECT 1 FROM supplier_invoice_attestations") == []

  async def test_returns_404_si_not_found_and_409_attest_not_pending(self, client: httpx.AsyncClient, books: AttestCompany) -> None:
    missing = await client.post(f"/supplier-invoices/{uuid4()}/reject", json={})
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "SI_NOT_FOUND")
    done = await books.invoice(status="approved", approved_at="2026-10-01T09:00:00Z")
    res = await client.post(f"/supplier-invoices/{done}/reject", json={})
    assert (res.status_code, res.json()["error"]["code"]) == (409, "ATTEST_NOT_PENDING")

  async def test_rejects_as_the_signed_in_user_with_the_comment(self, client: httpx.AsyncClient, books: AttestCompany, told: Told) -> None:
    await books.policy()
    invoice = await books.invoice()
    res = await client.post(f"/supplier-invoices/{invoice}/reject", json={"comment": "Fel belopp"})
    assert res.status_code == 200, res.text
    stored = await rows(books.session, "SELECT id, user_id, source, comment, decision FROM supplier_invoice_attestations")
    assert [(str(r["user_id"]), r["source"], r["comment"], r["decision"]) for r in stored] == [(books.anna, "app", "Fel belopp", "rejected")]
    assert res.json()["data"] == {"supplier_invoice_id": invoice, "attestation_id": str(stored[0]["id"]), "status": "registered"}
    assert told == [(books.anna, invoice, "rejected", "Fel belopp")]
