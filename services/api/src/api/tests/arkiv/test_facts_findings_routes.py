"""Ports of src/app/api/arkiv/{facts,facts/[id]/revert,findings,findings/[id]}/__tests__/route.test.ts."""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.tests.arkiv.conftest import break_table, insert, insert_fact
from api.tests.documents.conftest import insert_doc, make_viewer, row
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_finding(session: AsyncSession, tenant: Seeded, key: str = "settings_mismatch:moms_period", **columns: Any) -> UUID:
  base = {"kind": "settings_mismatch", "severity": "warning", "subject_kind": "company", "detail": {"field": "moms_period"}}
  return await insert(session, "arkiv_findings", **{"company_id": tenant.company_id, "key": key, **base, **columns})


class TestFacts:
  async def test_is_404_outside_the_rollout(self, client: httpx.AsyncClient, tenant: Seeded) -> None:
    assert (await client.get("/arkiv/facts")).status_code == 404

  async def test_needs_a_subject_id_for_anything_but_the_company(self, client: httpx.AsyncClient, brain: Seeded) -> None:
    res = await client.get("/arkiv/facts?subject_kind=agreement")
    assert (res.status_code, res.json()) == (400, {"error": "subject_id krävs."})
    assert (await client.get("/arkiv/facts?subject_kind=car")).status_code == 400

  async def test_returns_the_live_facts_with_their_document_and_how_many_readings_they_replaced(
    self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession
  ) -> None:
    doc = await insert_doc(session, brain, file_name="registerutdrag.jpg")
    live = await insert_fact(
      session,
      brain,
      "vat_period",
      "kvartal",
      valid_from="2026-01-01",
      sys_from="2026-09-15T00:00:00Z",
      source_kind="registry",
      source_document_id=doc,
      sources=[{"document_id": str(doc), "page": 1, "quote": "kvartal"}],
    )
    await insert_fact(
      session, brain, "vat_period", "helt beskattningsår", sys_from="2026-09-01T00:00:00Z", sys_to="2026-09-15T00:00:00Z", source_document_id=doc
    )
    await insert_fact(session, brain, "f_skatt", "approved", rank="deprecated", deprecation_reason="fel")
    await insert_fact(session, brain, "amount", "ett avtals", subject_kind="agreement", subject_id=uuid4())
    res = await client.get("/arkiv/facts")
    assert res.status_code == 200
    [fact] = res.json()["data"]
    assert fact.pop("sys_from").startswith("2026-09-15T00:00:00")
    assert fact == {
      "fact_id": str(live),
      "predicate": "vat_period",
      "label": "Momsperiod",
      "value_text": "kvartal",
      "valid_from": "2026-01-01",
      "valid_to": None,
      "source_kind": "registry",
      "source": {"document_id": str(doc), "file_name": "registerutdrag.jpg", "page": 1, "quote": "kvartal"},
      "earlier_readings": 1,
    }


class TestRevert:
  async def test_is_403_for_a_viewer_and_reverts_nothing(self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession) -> None:
    fact = await insert_fact(session, brain, "vat_period", "kvartal")
    await make_viewer(session, brain)
    assert (await client.post(f"/arkiv/facts/{fact}/revert", json={"reason": "fel"})).status_code == 403
    assert await row(session, "SELECT rank FROM company_facts WHERE id = :f", f=fact) == {"rank": "normal"}

  async def test_needs_a_reason_an_own_fact_and_a_fact_not_already_deprecated(self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession) -> None:
    other = await seed_company(session)
    fact = await insert_fact(session, brain, "vat_period", "kvartal", rank="deprecated", deprecation_reason="fel")
    assert (await client.post(f"/arkiv/facts/{fact}/revert", json={"reason": " "})).status_code == 400
    foreign = await insert_fact(session, other, "vat_period", "kvartal")
    assert (await client.post(f"/arkiv/facts/{foreign}/revert", json={"reason": "fel"})).status_code == 404
    res = await client.post(f"/arkiv/facts/{fact}/revert", json={"reason": "fel"})
    assert (res.status_code, res.json()) == (409, {"error": "Faktumet är redan avfärdat."})

  async def test_reverts_with_the_person_on_the_reason(self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession) -> None:
    before = await insert_fact(session, brain, "vat_period", "helår", sys_from="2026-08-01T00:00:00Z", sys_to="2026-09-01T00:00:00Z")
    fact = await insert_fact(session, brain, "vat_period", "kvartal", supersedes_id=before, sys_from="2026-09-01T00:00:00Z")
    res = await client.post(f"/arkiv/facts/{fact}/revert", json={"reason": "Fel sida lästes."})
    assert res.status_code == 200
    reinstated = res.json()["data"]["reinstated_fact_id"]
    assert res.json() == {"data": {"fact_id": str(fact), "reinstated_fact_id": reinstated}}
    assert await row(session, "SELECT rank, deprecation_reason FROM company_facts WHERE id = :f", f=fact) == {
      "rank": "deprecated",
      "deprecation_reason": f"Fel sida lästes. ({brain.user_id})",
    }
    assert await row(session, "SELECT value_text, sys_to FROM company_facts WHERE id = :f", f=UUID(reinstated)) == {"value_text": "helår", "sys_to": None}


class TestFindings:
  async def test_answers_an_empty_list_outside_the_rollout(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    await insert_finding(session, tenant)
    res = await client.get("/arkiv/findings")
    assert (res.status_code, res.json()) == (200, {"data": []})

  async def test_lists_the_companys_open_findings_warnings_first(self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession) -> None:
    detail = {"field": "moms_period", "current": "quarterly", "proposed": "yearly"}
    info = await insert_finding(session, brain, "a", severity="info", first_seen_at="2026-09-20T00:00:00Z")
    old = await insert_finding(session, brain, "b", detail=detail, first_seen_at="2026-09-14T00:00:00Z")
    new = await insert_finding(session, brain, "c", first_seen_at="2026-09-15T00:00:00Z")
    await insert_finding(session, brain, "d", status="dismissed")
    await insert_finding(session, await seed_company(session))
    res = await client.get("/arkiv/findings")
    assert res.status_code == 200
    data = res.json()["data"]
    assert [f["finding_id"] for f in data] == [str(new), str(old), str(info)]
    assert (data[1]["kind"], data[1]["key"], data[1]["detail"], data[1]["subject_id"]) == ("settings_mismatch", "b", detail, None)

  async def test_answers_500_without_internals_when_the_read_fails(self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession) -> None:
    await break_table(session, "arkiv_findings")
    res = await client.get("/arkiv/findings")
    assert res.status_code == 500
    assert "arkiv_findings" not in res.text


class TestCloseFinding:
  async def test_is_403_for_a_viewer_and_writes_nothing(self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession) -> None:
    finding = await insert_finding(session, brain)
    await make_viewer(session, brain)
    assert (await client.post(f"/arkiv/findings/{finding}", json={"resolution": "dismissed"})).status_code == 403
    assert await row(session, "SELECT status FROM arkiv_findings WHERE id = :f", f=finding) == {"status": "open"}

  @pytest.mark.parametrize("body", [{"resolution": "ignored"}, {"resolution": "dismissed", "note": "because"}])
  async def test_refuses_a_resolution_or_a_note_it_does_not_know(self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession, body: Any) -> None:
    assert (await client.post(f"/arkiv/findings/{await insert_finding(session, brain)}", json=body)).status_code == 400

  async def test_is_404_for_a_finding_that_is_not_open_or_not_the_companys(self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession) -> None:
    other = await seed_company(session)
    for finding in (await insert_finding(session, brain, status="resolved"), await insert_finding(session, other)):
      assert (await client.post(f"/arkiv/findings/{finding}", json={"resolution": "dismissed"})).status_code == 404

  @pytest.mark.parametrize(("resolution", "status"), [("applied", "resolved"), ("dismissed", "dismissed")])
  async def test_closes_the_finding_as_applied_or_dismissed_stamped_with_the_person(
    self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession, events: list[Any], resolution: str, status: str
  ) -> None:
    finding = await insert_finding(session, brain)
    res = await client.post(f"/arkiv/findings/{finding}", json={"resolution": resolution})
    assert (res.status_code, res.json()) == (200, {"data": {"finding_id": str(finding), "status": status}})
    closed = await row(
      session, "SELECT status, resolution, resolved_by_user_id, resolved_at IS NOT NULL AS stamped FROM arkiv_findings WHERE id = :f", f=finding
    )
    assert closed == {"status": status, "resolution": resolution, "resolved_by_user_id": brain.user_id, "stamped": True}
    assert events == []

  async def test_stores_why_a_missing_document_was_dismissed(self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession, events: list[Any]) -> None:
    finding = await insert_finding(session, brain, kind="document_expected", detail={"rule": "loan"})
    res = await client.post(f"/arkiv/findings/{finding}", json={"resolution": "dismissed", "note": "not_applicable"})
    assert (res.status_code, res.json()) == (200, {"data": {"finding_id": str(finding), "status": "dismissed"}})
    assert await row(session, "SELECT resolution_note FROM arkiv_findings WHERE id = :f", f=finding) == {"resolution_note": "not_applicable"}
    assert events == [
      (
        "arkiv_missing_resolved",
        {
          "companyId": str(brain.company_id),
          "userId": str(brain.user_id),
          "rule": "loan",
          "resolution": "dismissed",
          "note": "not_applicable",
          "by": "person",
        },
      )
    ]
