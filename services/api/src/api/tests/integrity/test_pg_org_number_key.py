"""Port of tests/pg/org-number-key.pg.test.ts: public.org_number_key, public.party_org_key and
public.normalize_org_number (20261101120000), the SQL side of lib/invariants/org-number.ts. One table of written forms
through both languages, then the writes that read the key: the party link trigger, the provider migration and the
customer merge.

In Fortknox org_number_key (sql_keep) and normalize_org_number (sql_integrity) stay SQL; party_org_key is a
python_service helper with no SQL function (replaced). The table holds each against the TS answers recorded at the pin
(parity platform/tests09_values, platform_tests09_oracle.ts): the two SQL functions, and the Python ports of all three
(api.common.invariants.org_number), which the python_service doors read.

The party link trigger (the kept link_party_on_role_write) runs. resolve_provider_migration_party (and the
create_provider_migration_job it needs) is import_export's and customer_merge_preview is parties.api.04's: those cases
are needs_stub on the stubs in api.migration_providers.service and api.customers.merge.

LEGAL passes the check digit; PERSON is a fabricated samordningsnummer.
"""

import json
from uuid import UUID, uuid4

import pytest
from api.common.invariants.org_number import normalize_org_number, org_number_key, party_org_key
from api.customers.merge import customer_merge_preview
from api.migration_providers.service import create_provider_migration_job, resolve_provider_migration_party
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.parity.conftest import load_parity
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LEGAL = "5566778899"
PERSON = "8003740118"

FORMS = load_parity("platform/tests09_values.expected.json.gz").cases[0].result["orgForms"]


async def sql_value(session: AsyncSession, fn: str, raw: str | None) -> str | None:
  return (await session.execute(text(f"SELECT public.{fn}(CAST(:raw AS text))"), {"raw": raw})).scalar_one()


async def customer(session: AsyncSession, c: Seeded, org: str, customer_type: str = "swedish_business") -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO customers (company_id, user_id, name, customer_type, org_number)
        VALUES (:c, :u, :name, :type, :org) RETURNING id
      """),
      {"c": c.company_id, "u": c.user_id, "name": f"Kund {uuid4()}", "type": customer_type, "org": org},
    )
  ).scalar_one()


async def migration_job(session: AsyncSession, c: Seeded) -> UUID:
  consent = uuid4()
  await session.execute(
    text("INSERT INTO provider_consents (id, company_id, name, provider, org_number) VALUES (:id, :c, 'Nyckeln', 'visma', :org)"),
    {"id": consent, "c": c.company_id, "org": LEGAL},
  )
  await session.execute(
    text("INSERT INTO provider_consent_tokens (consent_id, provider, access_token) VALUES (:id, 'visma', 'not-a-real-token')"), {"id": consent}
  )
  await session.execute(
    text("""
      INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status)
      VALUES (:c, :u, 'test.se', md5(CAST(:c AS text)), 4, 'completed')
    """),
    {"c": c.company_id, "u": c.user_id},
  )
  job = await create_provider_migration_job(session, c.company_id, c.user_id, consent, ["customers"], None)
  return job["id"]


async def resolve_party(session: AsyncSession, job_id: UUID, source_id: str, org: str) -> UUID:
  row = {"name": "Från leverantören", "customer_type": "swedish_business", "org_number": org}
  return await resolve_provider_migration_party(session, job_id, "customers", source_id, row)


class TestOneKeyInBothLanguages:
  @pytest.mark.parametrize("case", FORMS, ids=lambda c: json.dumps(c["form"]))
  async def test_reads_the_same_in_sql_and_typescript(self, session: AsyncSession, case: dict[str, str | None]) -> None:
    form = case["form"]
    assert await sql_value(session, "org_number_key", form) == case["orgNumberKey"]
    assert await sql_value(session, "normalize_org_number", form) == case["normalizeOrgNumber"]
    assert org_number_key(form) == case["orgNumberKey"]
    assert party_org_key(form) == case["partyOrgKey"]
    assert normalize_org_number(form) == case["normalizeOrgNumber"]

  async def test_a_12_digit_value_without_a_century_is_not_cut_to_the_number_at_its_tail(self, session: AsyncSession) -> None:
    assert await sql_value(session, "normalize_org_number", f"83{LEGAL}") is None
    assert await sql_value(session, "normalize_org_number", f"16{LEGAL}") == LEGAL


class TestThePartyARoleRowLinksTo:
  async def test_a_12_digit_value_without_a_century_writes_no_org_number_onto_the_party(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    customer_id = await customer(session, c, f"83{LEGAL}")
    org = (
      await session.execute(text("SELECT p.org_number FROM customers k JOIN parties p ON p.id = k.party_id WHERE k.id = :id"), {"id": customer_id})
    ).scalar_one()
    assert org is None

  async def test_the_century_form_of_a_company_lands_on_the_party_of_its_10_digit_form(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    first = await customer(session, c, LEGAL)
    second = await customer(session, c, f"16{LEGAL}")
    parties = (await session.execute(text("SELECT party_id FROM customers WHERE id IN (:a, :b)"), {"a": first, "b": second})).scalars().all()
    assert len(parties) == 2
    assert len(set(parties)) == 1


@pytest.mark.needs_stub("api.migration_providers.service.create_provider_migration_job")
@pytest.mark.needs_stub("api.migration_providers.service.resolve_provider_migration_party")
class TestResolveProviderMigrationParty:
  @pytest.mark.parametrize("written", [f"16{LEGAL}", "556677-8899", LEGAL])
  async def test_adopts_the_card_holding_the_same_number_written(self, session: AsyncSession, written: str) -> None:
    c = await seed_company(session)
    card = await customer(session, c, LEGAL)
    job = await migration_job(session, c)
    assert await resolve_party(session, job, "src-1", written) == card

  async def test_never_adopts_a_card_of_another_country_with_the_same_digits(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    card = await customer(session, c, f"BE{LEGAL}", "eu_business")
    job = await migration_job(session, c)
    assert await resolve_party(session, job, "src-2", f"FR{LEGAL}") != card
    assert await resolve_party(session, job, "src-3", f"be{LEGAL}") == card

  async def test_never_adopts_on_a_value_that_names_no_number_at_all(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    job = await migration_job(session, c)
    first = await resolve_party(session, job, "src-4", "-")
    second = await resolve_party(session, job, "src-5", "--")
    assert first != second


def conflict(answer: dict[str, object]) -> bool:
  details = answer.get("details")
  return (
    answer.get("ok") is False
    and answer.get("code") == "CUSTOMER_MERGE_IDENTITY_CONFLICT"
    and isinstance(details, dict)
    and details.get("field") == "org_number"
  )


@pytest.mark.needs_stub("api.customers.merge.customer_merge_preview")
class TestCustomerMergePreview:
  async def test_sees_two_cards_of_one_number_as_one_identity_in_any_written_form(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    survivor = await customer(session, c, LEGAL)
    for written in (f"16{LEGAL}", "556677-8899"):
      merged = await customer(session, c, written)
      assert (await customer_merge_preview(session, c.company_id, survivor, [merged], c.user_id))["ok"] is True

  async def test_refuses_83_and_a_number_against_that_number_the_tail_is_not_the_identity(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    survivor = await customer(session, c, LEGAL)
    merged = await customer(session, c, f"83{LEGAL}")
    assert conflict(await customer_merge_preview(session, c.company_id, survivor, [merged], c.user_id))

  async def test_refuses_two_countries_with_the_same_digits(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    survivor = await customer(session, c, f"BE{LEGAL}", "eu_business")
    merged = await customer(session, c, f"FR{LEGAL}", "eu_business")
    assert conflict(await customer_merge_preview(session, c.company_id, survivor, [merged], c.user_id))
