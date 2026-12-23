"""Ports of the year-end route tests of bookkeeping.api.13:

- src/app/api/bookkeeping/fiscal-periods/__tests__/deferred-tax-route.test.ts (6)
- src/app/api/bookkeeping/fiscal-periods/__tests__/forenklat-arsbokslut-route.test.ts (5)
- src/app/api/bookkeeping/fiscal-periods/[id]/arsredovisning/signatures/from-roles/__tests__/route.test.ts (3), with
  the cases of the roster itself, which the TS left untested, and of the signing request, which has no TS test

The services are the closing and corporate modules' and stubbed here; the TS mocked the same functions."""

from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.closing import deferred_tax, forenklat_arsbokslut
from api.closing import service as closing
from api.closing.deferred_tax import DeferredTaxNotApplicableError
from api.closing.forenklat_arsbokslut import ForenklatArsbokslutFile
from api.corporate import service as corporate
from api.models.user import User
from api.settings import settings
from api.sie import service as sie
from api.tests.bookkeeping.conftest import anonymous, answers, error_code, insert_period
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PERIOD = "11111111-1111-4111-8111-111111111111"


@pytest_asyncio.fixture
async def period(session: AsyncSession, user: User, company: UUID) -> UUID:
  return await insert_period(session, company, user.id, "2026-01-01", "2026-12-31", name="2026")


def path(period_id: Any, tail: str) -> str:
  return f"/bookkeeping/fiscal-periods/{period_id}/{tail}"


class TestDeferredTax:
  BODY = {"loss_recognised": True, "loss_reason": "Ny storkund ger överskott.", "manual_items": []}

  async def test_401_without_a_session(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    saved = answers(monkeypatch, deferred_tax, "save_deferred_tax_assessment")
    assert (await anonymous(app, "PUT", path(PERIOD, "deferred-tax"), json=self.BODY)).status_code == 401
    assert saved == []

  async def test_400_when_a_recognised_loss_has_no_reason(self, client: httpx.AsyncClient, period: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    saved = answers(monkeypatch, deferred_tax, "save_deferred_tax_assessment")
    assert (await client.put(path(period, "deferred-tax"), json={"loss_recognised": True, "manual_items": []})).status_code == 400
    assert saved == []

  async def test_404_for_a_period_of_another_company(self, client: httpx.AsyncClient, company: UUID, other_company_period: UUID) -> None:
    for res in (
      await client.put(path(other_company_period, "deferred-tax"), json=self.BODY),
      await client.get(path(other_company_period, "deferred-tax")),
      await client.get(path("not-a-uuid", "deferred-tax")),
    ):
      assert res.status_code == 404
      assert error_code(res) == "PERIOD_NOT_FOUND"

  async def test_saves_the_inputs_and_answers_the_recalculated_dispositions(
    self, client: httpx.AsyncClient, user: User, company: UUID, period: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    saved = answers(monkeypatch, deferred_tax, "save_deferred_tax_assessment", self.BODY)
    built = answers(monkeypatch, closing, "build_dispositions_proposal", {"proposals": []})
    res = await client.put(path(period, "deferred-tax"), json=self.BODY)
    assert res.status_code == 200
    assert res.json()["data"] == {"proposals": []}
    assert saved == [(company, user.id, str(period), self.BODY)]
    assert built == [(company, str(period))]

  async def test_422_in_a_k2_year_and_refuses_a_locked_year(
    self, client: httpx.AsyncClient, session: AsyncSession, period: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    saved = answers(monkeypatch, deferred_tax, "save_deferred_tax_assessment", DeferredTaxNotApplicableError())
    assert (await client.put(path(period, "deferred-tax"), json=self.BODY)).status_code == 422
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": period})
    locked = await client.put(path(period, "deferred-tax"), json=self.BODY)
    # PERIOD_LOCKED is a 400 in the error catalogue.
    assert (locked.status_code, error_code(locked)) == (400, "PERIOD_LOCKED")
    assert len(saved) == 1

  async def test_reads_the_inputs_and_the_years_movements(
    self, client: httpx.AsyncClient, company: UUID, period: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    movements = {"liability": {"opening": 0, "change": 0, "closing": 0}, "byKind": []}
    loaded = answers(monkeypatch, deferred_tax, "load_deferred_tax_assessment", self.BODY)
    answers(monkeypatch, deferred_tax, "deferred_tax_movements", movements)
    res = await client.get(path(period, "deferred-tax"))
    assert res.status_code == 200
    assert res.json()["data"] == {"assessment": self.BODY, "movements": movements}
    assert loaded == [(company, str(period))]


@pytest.fixture
def leases(monkeypatch: pytest.MonkeyPatch) -> list[str]:
  """The SIE read lease of the live reads (import_export's), passed through as the TS mocked it."""
  purposes: list[str] = []

  async def lease(session: Any, company_id: Any, purpose: str, fn: Any) -> Any:
    purposes.append(purpose)
    return await fn()

  monkeypatch.setattr(sie, "with_sie_period_read", lease)
  return purposes


class TestForenklatArsbokslut:
  URL = path(PERIOD, "forenklat-arsbokslut")
  REPORT = {"regelverk": "BFNAR 2010:1", "blockers": [], "warnings": []}

  async def test_401_without_a_session_on_every_door(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    read = answers(monkeypatch, forenklat_arsbokslut, "get_forenklat_arsbokslut")
    assert (await anonymous(app, "GET", self.URL)).status_code == 401
    assert (await anonymous(app, "PATCH", self.URL, json={"notes": "x"})).status_code == 401
    assert (await anonymous(app, "GET", f"{self.URL}/pdf")).status_code == 401
    assert read == []

  async def test_get_answers_the_report_for_the_active_company_and_maps_a_foreign_period_to_404_and_a_wrong_form_to_400(
    self, client: httpx.AsyncClient, user: User, company: UUID, leases: list[str], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    contexts: list[Any] = []
    outcomes = [
      OperationOutcome(ok=True, data=self.REPORT),
      OperationOutcome(ok=False, code="FISCAL_PERIOD_NOT_FOUND"),
      OperationOutcome(ok=False, code="FORENKLAT_ARSBOKSLUT_WRONG_LEGAL_FORM"),
    ]

    async def get(ctx: Any, period_id: str) -> OperationOutcome:
      contexts.append((ctx.company_id, ctx.user_id, period_id))
      return outcomes[len(contexts) - 1]

    monkeypatch.setattr(forenklat_arsbokslut, "get_forenklat_arsbokslut", get)
    responses = [await client.get(self.URL) for _ in outcomes]
    assert [r.status_code for r in responses] == [200, 404, 400]
    assert responses[0].json()["data"] == self.REPORT
    assert contexts[0] == (company, user.id, PERIOD)
    assert leases == ["report_export"] * 3

  async def test_patch_validates_the_body_and_saves_in_the_callers_name(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    updated = answers(monkeypatch, forenklat_arsbokslut, "update_forenklat_arsbokslut_inputs", OperationOutcome(ok=True, data={"notes": None}))
    body = {"eligibility_confirmed": True, "notes": "Not 1", "signatories": [{"name": "Ledamot A", "role": "ordförande"}]}
    assert (await client.patch(self.URL, json=body)).status_code == 200
    assert updated == [(PERIOD, body)]
    for bad in ({}, {"unknown": True}, {"signatories": [{"name": ""}]}, {"eligibility_confirmed": "yes"}):
      assert (await client.patch(self.URL, json=bad)).status_code == 400, bad
    assert len(updated) == 1

  async def test_patch_answers_404_for_a_foreign_period_and_needs_write_permission(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    answers(monkeypatch, forenklat_arsbokslut, "update_forenklat_arsbokslut_inputs", OperationOutcome(ok=False, code="FISCAL_PERIOD_NOT_FOUND"))
    assert (await client.patch(self.URL, json={"notes": "x"})).status_code == 404
    await session.execute(text("UPDATE company_members SET role = 'viewer' WHERE company_id = :c AND user_id = :u"), {"c": company, "u": user.id})
    assert (await client.patch(self.URL, json={"notes": "x"})).status_code == 403

  async def test_get_pdf_streams_the_document_and_refuses_it_with_422_while_blockers_hold(
    self, client: httpx.AsyncClient, company: UUID, leases: list[str], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    file = ForenklatArsbokslutFile(b"%PDF", "forenklat-arsbokslut-2026-12-31.pdf", "application/pdf")
    blocked = OperationOutcome(ok=False, code="FORENKLAT_ARSBOKSLUT_BLOCKED", details={"reason": "Räkenskapsåret är inte stängt."})
    answers(monkeypatch, forenklat_arsbokslut, "get_forenklat_arsbokslut_pdf_file", OperationOutcome(ok=True, data=file), blocked)
    res = await client.get(f"{self.URL}/pdf")
    assert (res.status_code, res.content) == (200, b"%PDF")
    assert res.headers["content-type"] == "application/pdf"
    assert res.headers["content-disposition"].startswith("inline")
    assert "forenklat-arsbokslut-2026-12-31.pdf" in res.headers["content-disposition"]
    assert res.headers["cache-control"] == "private, no-store, no-cache, must-revalidate"
    assert res.headers["pragma"] == "no-cache"
    refused = await client.get(f"{self.URL}/pdf")
    assert (refused.status_code, error_code(refused)) == (422, "FORENKLAT_ARSBOKSLUT_BLOCKED")
    assert leases == ["report_export"] * 2


class TestSignersFromRoles:
  URL = path(PERIOD, "arsredovisning/signatures/from-roles")
  ROLES = {
    "roles": [
      {"role": "styrelseledamot", "active": True, "party": {"kind": "person", "name": "Bo Berg"}},
      {"role": "styrelseordforande", "active": True, "party": {"kind": "person", "name": "Anna Andersson"}},
      {"role": "vd", "active": True, "party": {"kind": "person", "name": "Carl Citron"}},
      {"role": "styrelseledamot", "active": False, "party": {"kind": "person", "name": "Doris Dahl"}},
    ]
  }
  # A bound or declined signature does not count as on the roster, only an unbound pending one.
  ROSTER = [
    {"signer_name": "bo berg ", "status": "pending", "annual_report_version_id": None},
    {"signer_name": "Carl Citron", "status": "pending", "annual_report_version_id": "v-1"},
  ]
  CANDIDATES = [
    {"role": "Styrelseordförande", "signer_name": "Anna Andersson"},
    {"role": "Verkställande direktör", "signer_name": "Carl Citron"},
  ]

  async def test_is_401_without_a_session(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", self.URL)).status_code == 401

  async def test_answers_nobody_to_add_outside_the_bolaget_rollout_without_reading_the_registers(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", "someone-else")
    reads = [answers(monkeypatch, corporate, "load_roles"), answers(monkeypatch, closing, "list_signature_requests")]
    res = await client.get(self.URL)
    assert res.status_code == 200
    assert res.json() == {"data": {"candidates": []}}
    assert reads == [[], []]

  async def test_post_still_refuses_outside_the_bolaget_rollout(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", "someone-else")
    read = answers(monkeypatch, corporate, "load_roles")
    res = await client.post(self.URL)
    assert res.status_code == 404
    assert error_code(res) == "BOLAGET_DISABLED"
    assert read == []

  async def test_lists_the_board_members_and_vd_not_on_the_roster(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", str(company))
    answers(monkeypatch, corporate, "load_roles", self.ROLES)
    listed = answers(monkeypatch, closing, "list_signature_requests", self.ROSTER)
    assert (await client.get(self.URL)).json() == {"data": {"candidates": self.CANDIDATES}}
    assert listed == [(company, PERIOD)]

  async def test_adds_each_through_the_rosters_own_rules(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", str(company))
    answers(monkeypatch, corporate, "load_roles", self.ROLES)
    answers(monkeypatch, closing, "list_signature_requests", self.ROSTER)
    exists = OperationOutcome(ok=False, code="ARSREDOVISNING_SIGNER_ALREADY_EXISTS")
    added = answers(monkeypatch, closing, "add_arsredovisning_signatory", exists, OperationOutcome(ok=True, data={"id": "s-2"}))
    assert (await client.post(self.URL)).json() == {"data": {"added": [{"id": "s-2"}]}}
    assert added == [(PERIOD, candidate, {"dry_run": False}) for candidate in self.CANDIDATES]

  async def test_passes_any_other_refusal_through(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", str(company))
    answers(monkeypatch, corporate, "load_roles", self.ROLES)
    answers(monkeypatch, closing, "list_signature_requests", [])
    added = answers(monkeypatch, closing, "add_arsredovisning_signatory", OperationOutcome(ok=False, code="PERIOD_NOT_FOUND"))
    res = await client.post(self.URL)
    assert (res.status_code, error_code(res)) == (404, "PERIOD_NOT_FOUND")
    assert len(added) == 1


class TestSigningRequest:
  """No TS test: the route's own behaviour."""

  VERSION = "22222222-2222-4222-8222-222222222222"
  URL = path(PERIOD, f"arsredovisning/versions/{VERSION}/signing-request")
  SIGNATURE = "33333333-3333-4333-8333-333333333333"

  async def test_401_403_and_404_for_a_malformed_id(
    self, app: FastAPI, client: httpx.AsyncClient, company: UUID, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    requested = answers(monkeypatch, closing, "request_arsredovisning_signatures")
    assert (await anonymous(app, "POST", self.URL, json={"signers": []})).status_code == 401
    for url in (path(PERIOD, "arsredovisning/versions/v1/signing-request"), path("p1", f"arsredovisning/versions/{self.VERSION}/signing-request")):
      res = await client.post(url, json={"signers": []})
      assert (res.status_code, error_code(res)) == (404, "NOT_FOUND")
    await session.execute(text("UPDATE company_members SET role = 'viewer' WHERE company_id = :c AND user_id = :u"), {"c": company, "u": user.id})
    assert (await client.post(self.URL, json={"signers": []})).status_code == 403
    assert requested == []

  @pytest.mark.parametrize(
    "body",
    [
      {},
      {"signers": [], "extra": 1},
      {"signers": [{"signature_id": "x"}]},
      {"signers": [{"signature_id": SIGNATURE, "email": "inte-en-adress"}]},
      {"signers": [], "expires_in_days": 91},
    ],
  )
  async def test_400_for_an_invalid_body(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch, body: dict[str, Any]) -> None:
    requested = answers(monkeypatch, closing, "request_arsredovisning_signatures")
    assert (await client.post(self.URL, json=body)).status_code == 400
    assert requested == []

  async def test_sends_the_version_with_the_personnummer_lock_and_answers_201(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    requested = answers(monkeypatch, closing, "request_arsredovisning_signatures", OperationOutcome(ok=True, data={"signing_request_id": "sr-1"}))
    signer = {"signature_id": self.SIGNATURE, "personal_number": "19800101-0000"}
    res = await client.post(self.URL, json={"signers": [signer], "send_email": False})
    assert res.status_code == 201
    assert res.json() == {"data": {"signing_request_id": "sr-1"}}
    [(input_, options)] = requested
    assert options == {"dry_run": False}
    assert input_ == {
      "fiscal_period_id": PERIOD,
      "version_id": self.VERSION,
      "signers": [{**signer, "email": None, "user_id": None}],
      "message": None,
      "expires_in_days": None,
      "send_email": False,
      "created_via": "app",
    }

  async def test_passes_the_refusal_through(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, closing, "request_arsredovisning_signatures", OperationOutcome(ok=False, code="SIGNING_UNAVAILABLE"))
    assert error_code(await client.post(self.URL, json={"signers": []})) == "SIGNING_UNAVAILABLE"
