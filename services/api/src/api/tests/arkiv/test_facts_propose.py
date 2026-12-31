"""Port of src/lib/arkiv/facts/__tests__/propose.test.ts, against company_facts and the agents table."""

from typing import Any
from uuid import uuid4

import pytest
from api.arkiv.facts.propose import ProposeFactRefusal, commit_arkiv_propose_fact
from api.tests.arkiv.conftest import insert_agreement, insert_party
from api.tests.documents.conftest import insert_doc, row, rows
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def commit(session: AsyncSession, tenant: Seeded, **params: Any) -> dict[str, Any] | ProposeFactRefusal:
  return await commit_arkiv_propose_fact(session, tenant.user_id, tenant.company_id, {"rationale": "x", **params})


class TestCommitArkivProposeFact:
  async def test_refuses_bad_params_unknown_predicates_and_predicates_of_another_subject(self, session: AsyncSession, tenant: Seeded) -> None:
    company = {"subject_kind": "company", "subject_id": str(tenant.company_id), "value": 44}
    assert await commit(session, tenant, subject_kind="company") == ProposeFactRefusal(
      "Invalid subject_id: Invalid input: expected string, received undefined", 400
    )
    assert await commit(session, tenant, **company, predicate="shoe_size") == ProposeFactRefusal("Okänt faktum: predikatet finns inte i vokabulären.", 400)
    assert await commit(session, tenant, **company, predicate="amount") == ProposeFactRefusal("Faktumet amount gäller agreement, inte company.", 400)

  async def test_refuses_a_subject_that_is_not_the_companys(self, session: AsyncSession, tenant: Seeded) -> None:
    refusal = ProposeFactRefusal("Ämnet hittades inte i bolaget.", 404)
    assert await commit(session, tenant, subject_kind="company", subject_id=str(uuid4()), predicate="vat_period", value="kvartal") == refusal
    other = await seed_company(session)
    theirs = await insert_agreement(session, other, await insert_doc(session, other))
    assert await commit(session, tenant, subject_kind="agreement", subject_id=str(theirs), predicate="amount", value=1) == refusal
    assert await rows(session, "SELECT id FROM company_facts") == []

  async def test_records_the_approved_fact_with_the_agent_as_asserter_and_the_approver_as_approved_by(self, session: AsyncSession, tenant: Seeded) -> None:
    document = await insert_doc(session, tenant)
    agreement = await insert_agreement(session, tenant, document)
    rationale = "Tillägget sänker uppsägningstiden."
    out = await commit(
      session,
      tenant,
      subject_kind="agreement",
      subject_id=str(agreement),
      predicate="notice_months",
      value=6,
      rationale=rationale,
      evidence={"document_id": str(document), "page": 2, "quote": "sex månader"},
    )
    found = await row(session, "SELECT f.*, a.kind, a.name, a.version FROM company_facts f JOIN agents a ON a.id = f.asserted_by_agent_id")
    assert found is not None
    assert out == {"fact_id": str(found["id"]), "subject_kind": "agreement", "subject_id": str(agreement), "predicate": "notice_months", "value": 6}
    assert (found["value"], found["source_kind"], found["source_document_id"], found["approved_by_user_id"], found["rationale"]) == (
      6,
      "agent",
      document,
      tenant.user_id,
      rationale,
    )
    assert (found["kind"], found["name"], found["version"]) == ("software", "mcp.propose_fact", "1")
    evidence = found["sources"][0]
    assert evidence.pop("at")
    assert evidence == {"document_id": str(document), "page": 2, "quote": "sex månader"}

  async def test_a_party_of_the_company_is_its_own_subject_but_no_predicate_is_about_one(self, session: AsyncSession, tenant: Seeded) -> None:
    party = await insert_party(session, tenant, "Almi")
    out = await commit(session, tenant, subject_kind="party", subject_id=str(party), predicate="amount", value=1)
    assert out == ProposeFactRefusal("Faktumet amount gäller agreement, inte party.", 400)
