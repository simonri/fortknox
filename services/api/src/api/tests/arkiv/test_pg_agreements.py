"""Port of tests/pg/arkiv-agreements.pg.test.ts (arkiv phase 4).

One agreement per document; one obligation per (agreement, kind, date); a link names exactly one target and is unique while
live; derived deadlines carry a unique source key; everything goes with its document.

Accounted's RLS read policies are the company scope here (PLAN 4.1 step 4, 4.2). A member's UPDATE of a derived agreement,
which RLS left at zero rows, is refused by the one member write path there is (api.corporate.commitments.agreements); no member path
inserts an obligation of a derived agreement, so that denial (an RLS grant) has no counterpart.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.companies.scoping import company_scope
from api.corporate.commitments.agreements import update_agreement
from api.models.arkiv import Agreement, AgreementObligation
from api.models.documents import DocumentLink
from api.tests.arkiv.conftest import insert, insert_agreement, insert_party
from api.tests.corporate.conftest import rollout as rollout
from api.tests.documents.conftest import insert_doc, row
from api.tests.fixtures.pg import Seeded, insert_user, refused, scalar, seed_company
from api.tests.integrity.share_register_rows import operation
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class World:
  """A company with a document, a party and the agreement read from the document."""

  def __init__(self, session: AsyncSession, tenant: Seeded, document_id: UUID, party_id: UUID, agreement_id: UUID) -> None:
    self.session = session
    self.tenant = tenant
    self.document_id = document_id
    self.party_id = party_id
    self.agreement_id = agreement_id

  async def obligation(self, kind: str, due_on: str, status: str = "expected") -> UUID:
    return await insert(
      self.session,
      "agreement_obligations",
      company_id=self.tenant.company_id,
      agreement_id=self.agreement_id,
      kind=kind,
      due_on=due_on,
      amount=12500,
      status=status,
    )

  async def link(self, kind: str, party_id: UUID | None, agreement_id: UUID | None) -> UUID:
    return await insert(
      self.session,
      "document_links",
      company_id=self.tenant.company_id,
      document_id=self.document_id,
      target_kind=kind,
      party_id=party_id,
      agreement_id=agreement_id,
      basis="proven",
      method="org_number",
    )


async def insert_document(session: AsyncSession, tenant: Seeded) -> UUID:
  return await insert_doc(session, tenant, file_name="hyresavtal.pdf", doc_type="agreement.rental", page_count=3)


async def rental(session: AsyncSession, tenant: Seeded, document_id: UUID, party_id: UUID | None) -> UUID:
  terms: dict[str, Any] = {"amount": 12500, "period": "monthly", "starts_on": "2026-01-01", "ends_on": "2028-12-31"}
  return await insert_agreement(session, tenant, document_id, counterparty_party_id=party_id, **terms)


@pytest_asyncio.fixture
async def world(session: AsyncSession) -> World:
  tenant = await seed_company(session)
  document_id = await insert_document(session, tenant)
  party_id = await insert_party(session, tenant, "Fastighets AB Kvarnen", org_number="5560167452", origin="document")
  return World(session, tenant, document_id, party_id, await rental(session, tenant, document_id, party_id))


class TestAgreementsObligationsAndLinks:
  async def test_allows_one_agreement_per_document_and_a_counterparty_only_from_the_same_company(self, session: AsyncSession, world: World) -> None:
    async with refused(session, "agreements_source_document_id_key"):
      await rental(session, world.tenant, world.document_id, None)
    other = await seed_company(session)
    other_document = await insert_document(session, other)
    async with refused(session, "agreements_counterparty_party_id_company_id_fkey"):
      await rental(session, other, other_document, world.party_id)

  async def test_keeps_one_obligation_per_kind_and_date_and_ties_matched_to_a_transaction(self, session: AsyncSession, world: World) -> None:
    await world.obligation("payment", "2026-10-01")
    async with refused(session, "agreement_obligations_agreement_id_kind_due_on_key"):
      await world.obligation("payment", "2026-10-01")
    async with refused(session, "agreement_obligations_check"):
      await world.obligation("payment", "2026-11-01", "matched")
    async with refused(session, "agreement_obligations_kind_check"):
      await world.obligation("rent", "2026-12-01")

  async def test_names_exactly_one_link_target_keeps_live_links_unique_and_lets_the_same_link_return_after_retirement(
    self, session: AsyncSession, world: World
  ) -> None:
    async with refused(session, "document_links_check"):
      await world.link("party", world.party_id, world.agreement_id)
    async with refused(session, "document_links_check"):
      await world.link("agreement", world.party_id, None)
    link = await world.link("party", world.party_id, None)
    assert await scalar(session, "SELECT target_id FROM document_links WHERE id = :id", id=link) == world.party_id
    async with refused(session, "idx_document_links_live"):
      await world.link("party", world.party_id, None)
    await session.execute(text("UPDATE document_links SET retired_at = now(), retired_reason = 'test' WHERE id = :id"), {"id": link})
    await world.link("party", world.party_id, None)
    await world.link("agreement", None, world.agreement_id)
    live = await scalar(session, "SELECT count(*) FROM document_links WHERE document_id = :d AND retired_at IS NULL", d=world.document_id)
    assert live == 2

  async def test_lets_members_read_shows_strangers_nothing_and_leaves_a_derived_agreement_to_the_service(self, session: AsyncSession, world: World) -> None:
    await world.obligation("payment", "2026-10-01")
    await world.link("party", world.party_id, None)
    await world.link("agreement", None, world.agreement_id)
    stranger = await insert_user(session)

    async def read(user_id: UUID) -> dict[str, Any]:
      async with company_scope(session, user_id, world.tenant.company_id):
        agreements = await session.scalars(select(Agreement.title).where(Agreement.id == world.agreement_id))
        obligations = await session.scalar(select(func.count(AgreementObligation.id)).where(AgreementObligation.agreement_id == world.agreement_id))
        links = await session.scalars(
          select(DocumentLink.target_kind)
          .where(DocumentLink.document_id == world.document_id, DocumentLink.retired_at.is_(None))
          .order_by(DocumentLink.target_kind)
        )
        return {"agreements": list(agreements), "obligations": obligations, "links": [str(k) for k in links]}

    assert await read(world.tenant.user_id) == {"agreements": ["Hyresavtal Vasagatan 12"], "obligations": 1, "links": ["agreement", "party"]}
    assert await read(stranger) == {"agreements": [], "obligations": 0, "links": []}
    async with company_scope(session, world.tenant.user_id, world.tenant.company_id):
      refusal = await update_agreement(operation(session, world.tenant, world.tenant.user_id), str(world.agreement_id), {"amount": 1}, dry_run=False)
    assert refusal.code == "AGREEMENT_DERIVED"
    assert await scalar(session, "SELECT amount FROM agreements WHERE id = :id", id=world.agreement_id) == 12500

  async def test_accepts_derive_jobs_and_derive_activities(self, session: AsyncSession, world: World) -> None:
    ids = {"company_id": world.tenant.company_id, "document_id": world.document_id}
    await insert(session, "document_jobs", **ids, kind="derive")
    async with refused(session, "document_jobs_kind_check"):
      await insert(session, "document_jobs", **ids, kind="link")
    agent = await insert(session, "agents", kind="software", name="arkiv.derive", version=f"test-{uuid4()}")
    at = "2026-09-15T10:00:00Z"
    activity = await insert(session, "activities", **ids, agent_id=agent, kind="derive", started_at=at, ended_at=at, outcome="settled")
    assert await scalar(session, "SELECT kind FROM activities WHERE id = :id", id=activity) == "derive"

  async def test_gives_a_derived_deadline_one_live_row_per_source_key_and_removes_it_with_the_document(self, session: AsyncSession, world: World) -> None:
    await world.obligation("payment", "2026-10-01")
    await world.link("agreement", None, world.agreement_id)

    async def deadline() -> UUID:
      return await insert(
        session,
        "deadlines",
        company_id=world.tenant.company_id,
        title="Sista dag att säga upp hyresavtalet",
        due_date="2028-03-31",
        deadline_type="other",
        source="system",
        is_auto_generated=True,
        source_document_id=world.document_id,
        source_key=f"agreement:{world.agreement_id}:notice",
      )

    async def left() -> dict[str, Any] | None:
      return await row(
        session,
        """
          SELECT (SELECT count(*) FROM agreements WHERE id = :a) AS agreements,
                 (SELECT count(*) FROM agreement_obligations WHERE agreement_id = :a) AS obligations,
                 (SELECT count(*) FROM document_links WHERE document_id = :d) AS links,
                 (SELECT count(*) FROM deadlines WHERE source_document_id = :d) AS deadlines
        """,
        a=world.agreement_id,
        d=world.document_id,
      )

    await deadline()
    async with refused(session, "idx_deadlines_source_key"):
      await deadline()
    assert await left() == {"agreements": 1, "obligations": 1, "links": 1, "deadlines": 1}
    await session.execute(text("DELETE FROM document_attachments WHERE id = :d"), {"d": world.document_id})
    assert await left() == {"agreements": 0, "obligations": 0, "links": 0, "deadlines": 0}
