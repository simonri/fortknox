"""Port of src/lib/arkiv/agreements/__tests__/counterparty.test.ts, against the parties table and the real suggestion RPC."""

from typing import Any

import pytest
import pytest_asyncio
from api.arkiv.agreements.counterparty import CounterpartyInput, LinkedCounterparty, UnlinkedCounterparty, resolve_counterparty
from api.tests.arkiv.conftest import insert_party
from api.tests.documents.conftest import insert_doc, row, rows
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def base(session: AsyncSession, tenant: Seeded) -> dict[str, Any]:
  return {
    "company_id": tenant.company_id,
    "user_id": tenant.user_id,
    "document_id": await insert_doc(session, tenant),
    "citation": {"page": 1, "quote": "Almi AB (559536-5064)"},
  }


async def test_links_a_printed_organisation_number_to_the_live_party_that_carries_it(session: AsyncSession, tenant: Seeded, base: dict[str, Any]) -> None:
  await insert_party(session, await seed_company(session), "Almi, ett annat bolags", org_number="5595365064")
  live = await insert_party(session, tenant, "Almi", org_number="5595365064")
  await insert_party(session, tenant, "Almi, sammanslagen", org_number="5595365064", merged_into=live)
  found = await resolve_counterparty(session, CounterpartyInput(**base, name="Almi Stockholm AB", org_number="559536-5064"))
  assert found == LinkedCounterparty(str(live), "proven", "org_number", 1, created=False)
  assert len(await rows(session, "SELECT id FROM parties WHERE company_id = :c", c=tenant.company_id)) == 2


async def test_suggests_a_party_with_the_number_and_name_as_document_facts_when_none_exists_then_links_it(
  session: AsyncSession, tenant: Seeded, base: dict[str, Any]
) -> None:
  # A party merged into another is no longer the one that carries the number.
  into = await insert_party(session, tenant, "Almi Invest")
  await insert_party(session, tenant, "Almi, sammanslagen", org_number="5595365064", merged_into=into)
  found = await resolve_counterparty(session, CounterpartyInput(**base, name="Almi Stockholm AB", org_number="5595365064"))
  party = await row(session, "SELECT * FROM parties WHERE company_id = :c AND origin = 'document'", c=tenant.company_id)
  assert party
  assert found == LinkedCounterparty(str(party["id"]), "proven", "org_number", 1, created=True)
  assert (party["display_name"], party["org_number"], party["origin"], party["status"]) == ("Almi Stockholm AB", "5595365064", "document", "suggested")
  assert party["user_id"] == tenant.user_id
  facts = await rows(session, "SELECT field, value, source, reference FROM party_facts WHERE party_id = :p ORDER BY field DESC", p=party["id"])
  reference = {"document_id": str(base["document_id"]), "page": 1, "cited_text": "Almi AB (559536-5064)"}
  assert facts == [
    {"field": "org_number", "value": "5595365064", "source": "document", "reference": reference},
    {"field": "legal_name", "value": "Almi Stockholm AB", "source": "document", "reference": reference},
  ]


async def test_treats_an_invalid_organisation_number_as_absent_and_falls_back_to_the_name(session: AsyncSession, tenant: Seeded, base: dict[str, Any]) -> None:
  party = await insert_party(session, tenant, "Kvarnen AB")
  found = await resolve_counterparty(session, CounterpartyInput(**base, name="Kvarnen AB", org_number="5595365065"))
  assert found == LinkedCounterparty(str(party), "guessed", "name", 0.7, created=False)
  assert len(await rows(session, "SELECT id FROM parties WHERE company_id = :c", c=tenant.company_id)) == 1


async def test_refuses_to_guess_between_two_parties_that_fit_the_name(session: AsyncSession, tenant: Seeded, base: dict[str, Any]) -> None:
  await insert_party(session, tenant, "Fortnox")
  await insert_party(session, tenant, "Fortnox Aktiebolag", legal_name="FORTNOX")
  found = await resolve_counterparty(session, CounterpartyInput(**base, name="Fortnox", org_number=None))
  assert found == UnlinkedCounterparty("ambiguous")


async def test_suggests_a_party_from_the_name_alone_and_links_it_as_a_guess(session: AsyncSession, tenant: Seeded, base: dict[str, Any]) -> None:
  await insert_party(session, tenant, "Wasa Kredit AB", archived_at="2026-01-01T00:00:00Z")
  found = await resolve_counterparty(session, CounterpartyInput(**base, name="Wasa Kredit AB", org_number=None))
  suggested = await row(session, "SELECT id FROM parties WHERE company_id = :c AND archived_at IS NULL", c=tenant.company_id)
  assert suggested
  assert found == LinkedCounterparty(str(suggested["id"]), "guessed", "name", 0.6, created=True)


async def test_has_nothing_to_link_without_a_name_or_number(session: AsyncSession, tenant: Seeded, base: dict[str, Any]) -> None:
  assert await resolve_counterparty(session, CounterpartyInput(**base, name="  ", org_number=None)) == UnlinkedCounterparty("no_identity")
  assert await rows(session, "SELECT id FROM parties WHERE company_id = :c", c=tenant.company_id) == []
