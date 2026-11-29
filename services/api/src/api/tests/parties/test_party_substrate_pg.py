# ruff: noqa: E501 (the statements are kept on single lines, as the TS suites wrote them)
"""Ports of the parties substrate pg suites, which pin kept SQL (0001_baseline, 0003_reviewed_functions) on real Postgres:

- tests/pg/parties-phase0.pg.test.ts (3 cases): pg_trgm, trigram similarity, the reverted context-graph tables
- tests/pg/counterparty-aliases.pg.test.ts (4 cases; 3 ported, 1 dropped): counterparty_aliases' live-key unique index
  and vocabulary CHECKs, counterparty_directory's service read
- tests/pg/parties-substrate.pg.test.ts (9 cases; 8 ported, 1 dropped): the four tables, normalize_org_number,
  ensure_party, the live org-number index, the composite foreign keys, the migration-reset block, party_id SET NULL
- tests/pg/party-role-link-trigger.pg.test.ts (6 cases): link_party_on_role_write on customers and suppliers

Accounted's pool queries ran as the service role, each in a transaction of its own; here they run in the test
transaction with no acting user, and a refused statement runs in a savepoint (`refused`) so the test goes on.
withUserContext is `as_user` (app.user_id), which is what ensure_party's caller guard reads.

RLS (PLAN 4.1 step 4: Fortknox has no policies, roles or grants):
- counterparty-aliases "is visible to the company and invisible to a stranger" is dropped: it asserted the
  counterparty_aliases policies on a raw SELECT. The company scope is the app's, and those policy rows are closed by
  tests/tenancy/test_cross_tenant.py (every CompanyScoped model's ORM reads carry the company criteria).
- counterparty-aliases "readable by the service role and by nobody else": the service read is kept; the member half
  asserted a missing grant on a table with no company_id. No route or service reads the directory for a member.
- parties-substrate "creates the four tables with RLS enabled" keeps the table list; its rowsecurity half is the
  removed RLS.
- parties-substrate "RLS scopes parties and their child rows" is dropped: the parties, party_facts and
  party_identities policy rows are closed by tests/tenancy/test_cross_tenant.py, and the party RPCs' own company
  checks are pinned in test_party_rpcs_pg.py.
"""

from typing import Any
from uuid import UUID

import pytest
from api.tests.fixtures.pg import Seeded, as_user, insert_user, refused, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ORG = "5564300142"


async def q(session: AsyncSession, sql: str, **params: Any) -> Any:
  return (await session.execute(text(sql), params)).mappings().all()


async def one(session: AsyncSession, sql: str, **params: Any) -> Any:
  rows = await q(session, sql, **params)
  return dict(rows[0]) if rows else None


async def value(session: AsyncSession, sql: str, **params: Any) -> Any:
  return (await session.execute(text(sql), params)).scalar_one()


class TestPartiesPhase0:
  async def test_pg_trgm_is_installed(self, session: AsyncSession) -> None:
    assert await value(session, "SELECT count(*)::int AS n FROM pg_extension WHERE extname = 'pg_trgm'") == 1

  async def test_trigram_similarity_ranks_the_same_vendor_above_a_different_one(self, session: AsyncSession) -> None:
    row = await one(
      session,
      "SELECT extensions.similarity('levfakt beijer byggmaterial 097', 'beijer byggmaterial') AS same, extensions.similarity('levfakt beijer byggmaterial 097', 'skelleftea plat') AS other",
    )
    assert float(row["same"]) > float(row["other"])
    assert float(row["same"]) > 0.3

  async def test_the_reverted_context_graph_tables_are_gone(self, session: AsyncSession) -> None:
    n = await value(
      session,
      "SELECT count(*)::int AS n FROM pg_tables WHERE schemaname = 'public' AND tablename IN ('graph_counterparties', 'graph_transaction_counterparties')",
    )
    assert n == 0


async def insert_alias(session: AsyncSession, company_id: UUID, alias_key: str, **over: Any) -> UUID:
  return await value(
    session,
    """INSERT INTO public.counterparty_aliases (company_id, alias_key, sample_text, display_name, kind, source, confidence, band, superseded_at)
       VALUES (:c, :k, :sample, :display, :kind, :source, :confidence, :band, :superseded) RETURNING id""",
    c=company_id,
    k=alias_key,
    sample=over.get("sample_text", "SQSP WORKSP"),
    display=over.get("display_name", "Squarespace"),
    kind=over.get("kind", "merchant"),
    source=over.get("source", "model"),
    confidence=over.get("confidence", 0.85),
    band=over.get("band", "link"),
    superseded=over.get("superseded_at"),
  )


class TestCounterpartyAliases:
  async def test_allows_one_live_alias_per_key_and_a_new_one_once_the_old_is_superseded(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    await insert_alias(session, c.company_id, "anthropic")
    async with refused(session, match="duplicate key"):
      await insert_alias(session, c.company_id, "anthropic")
    await session.execute(
      text("UPDATE public.counterparty_aliases SET superseded_at = now() WHERE company_id = :c AND alias_key = 'anthropic'"), {"c": c.company_id}
    )
    assert await insert_alias(session, c.company_id, "anthropic", source="person", confidence=1, band="link")
    assert await insert_alias(session, c.company_id, "webhallen", source="ledger", confidence=0.96, band="link")

  async def test_rejects_a_kind_source_or_band_outside_the_vocabulary(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    async with refused(session, match="check constraint"):
      await insert_alias(session, c.company_id, "x", kind="guess")
    async with refused(session, match="check constraint"):
      await insert_alias(session, c.company_id, "y", band="maybe")


class TestCounterpartyDirectory:
  async def test_is_readable_by_the_service_path(self, session: AsyncSession) -> None:
    await seed_company(session)
    await session.execute(
      text("""INSERT INTO public.counterparty_directory (directory_key, display_name, kind, source, company_count)
              VALUES ('railway', 'Railway', 'merchant', 'promoted', 2)
              ON CONFLICT (directory_key) DO NOTHING""")
    )
    assert await value(session, "SELECT display_name FROM public.counterparty_directory WHERE directory_key = 'railway'") == "Railway"
    await session.execute(text("DELETE FROM public.counterparty_directory WHERE directory_key = 'railway'"))


async def ensure_party(session: AsyncSession, company_id: UUID, user_id: UUID, name: str, org: str | None) -> str:
  return str(await value(session, "SELECT public.ensure_party(:c, :u, :n, :o, 'company', 'manual') AS id", c=company_id, u=user_id, n=name, o=org))


class TestPartiesSubstrate:
  async def test_creates_the_four_tables(self, session: AsyncSession) -> None:
    rows = await q(
      session,
      "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename IN ('parties', 'party_facts', 'party_identities', 'party_decisions') ORDER BY tablename",
    )
    assert [r["tablename"] for r in rows] == ["parties", "party_decisions", "party_facts", "party_identities"]

  async def test_normalize_org_number_mirrors_the_typescript_rule(self, session: AsyncSession) -> None:
    row = await one(
      session,
      """SELECT public.normalize_org_number('559538-6219') AS a,
                public.normalize_org_number('16559538 6219') AS b,
                public.normalize_org_number('5595386218') AS c,
                public.normalize_org_number('abc') AS d,
                public.normalize_org_number(NULL) AS e""",
    )
    assert row["a"] == "5595386219"
    assert row["b"] == "5595386219"
    # wrong check digit
    assert row["c"] is None
    assert row["d"] is None
    assert row["e"] is None

  async def test_ensure_party_dedupes_on_org_number_inside_a_company_never_across_companies(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    first = await ensure_party(session, a.company_id, a.user_id, "Telia Sverige AB", "556430-0142")
    again = await ensure_party(session, a.company_id, a.user_id, "TELIA", "5564300142")
    other = await ensure_party(session, b.company_id, b.user_id, "Telia Sverige AB", "556430-0142")
    no_org1 = await ensure_party(session, a.company_id, a.user_id, "Kvartersfiket", None)
    no_org2 = await ensure_party(session, a.company_id, a.user_id, "Kvartersfiket", None)

    assert again == first
    assert other != first
    # name-only rows never merge at insert time
    assert no_org2 != no_org1

    row = await one(session, "SELECT display_name, org_number FROM public.parties WHERE id = :id", id=first)
    assert row == {"display_name": "Telia Sverige AB", "org_number": "5564300142"}

  async def test_keeps_one_live_party_per_org_number_and_company_but_lets_a_merged_loser_stay(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    await session.execute(
      text("INSERT INTO public.parties (company_id, user_id, display_name, org_number) VALUES (:c, :u, 'Beijer Byggmaterial AB', '5560125790')"),
      {"c": c.company_id, "u": c.user_id},
    )
    async with refused(session) as refusal:
      await session.execute(
        text("INSERT INTO public.parties (company_id, user_id, display_name, org_number) VALUES (:c, :u, 'BEIJER', '5560125790')"),
        {"c": c.company_id, "u": c.user_id},
      )
    assert refusal.sqlstate == "23505"

    # A merged duplicate leaves the live index, so the loser row survives for undo.
    winner = await value(session, "SELECT id FROM public.parties WHERE company_id = :c AND org_number = '5560125790'", c=c.company_id)
    await session.execute(
      text("INSERT INTO public.parties (company_id, user_id, display_name, org_number, merged_into) VALUES (:c, :u, 'BEIJER', '5560125790', :w)"),
      {"c": c.company_id, "u": c.user_id, "w": winner},
    )

  async def test_a_supplier_in_a_company_archived_by_a_migration_reset_cannot_take_a_party_id(self, session: AsyncSession) -> None:
    """Why the party backfill skips archived companies."""
    frozen = await seed_company(session)
    replacement = await seed_company(session)
    supplier = await value(
      session, "INSERT INTO public.suppliers (company_id, user_id, name) VALUES (:c, :u, 'Frozen Supplier') RETURNING id", c=frozen.company_id, u=frozen.user_id
    )
    await session.execute(
      text("""INSERT INTO public.company_migration_resets (source_company_id, replacement_company_id, actor_id, reason, confirmation_snapshot, source_counts)
              VALUES (:s, :r, :u, 'pg test: the party backfill must skip archived companies', '{}'::jsonb, '{}'::jsonb)"""),
      {"s": frozen.company_id, "r": replacement.company_id, "u": frozen.user_id},
    )
    before = await value(session, "SELECT party_id FROM public.suppliers WHERE id = :id", id=supplier)
    async with refused(session) as refusal:
      await session.execute(text("UPDATE public.suppliers SET party_id = NULL WHERE id = :id"), {"id": supplier})
    assert refusal.sqlstate == "P0001"
    assert await value(session, "SELECT party_id FROM public.suppliers WHERE id = :id", id=supplier) == before

  async def test_ensure_party_refuses_a_p_user_id_that_is_not_the_authenticated_caller(self, session: AsyncSession) -> None:
    mine = await seed_company(session)
    other = await seed_company(session)
    async with as_user(session, mine.user_id, mine.company_id):
      async with refused(session) as refusal:
        await session.execute(text("SELECT public.ensure_party(:c, :u, 'Spoofed AB', NULL, 'company', 'manual')"), {"c": mine.company_id, "u": other.user_id})
      assert refusal.sqlstate == "42501"
      own = await ensure_party(session, mine.company_id, mine.user_id, "Own AB", None)
    assert len(own) == 36
    UUID(own)

  async def test_refuses_to_attach_facts_identities_decisions_roles_or_merges_to_another_companys_party(self, session: AsyncSession) -> None:
    mine = await seed_company(session)
    theirs = await seed_company(session)
    foreign = await value(
      session,
      "INSERT INTO public.parties (company_id, user_id, display_name) VALUES (:c, :u, 'Telenor Sverige AB') RETURNING id",
      c=theirs.company_id,
      u=theirs.user_id,
    )
    params = {"p": foreign, "c": mine.company_id, "u": mine.user_id}
    statements = [
      "INSERT INTO public.party_facts (party_id, company_id, user_id, field, value, source) VALUES (:p, :c, :u, 'legal_name', '\"x\"'::jsonb, 'user')",
      "INSERT INTO public.party_identities (party_id, company_id, user_id, scheme, value, source) VALUES (:p, :c, :u, 'bankgiro', '12345678', 'user')",
      "INSERT INTO public.party_decisions (party_id, company_id, user_id, kind) VALUES (:p, :c, :u, 'confirm')",
      "INSERT INTO public.suppliers (company_id, user_id, name, party_id) VALUES (:c, :u, 'Telenor', :p)",
      "INSERT INTO public.customers (company_id, user_id, name, party_id) VALUES (:c, :u, 'Telenor', :p)",
      "INSERT INTO public.parties (company_id, user_id, display_name, merged_into) VALUES (:c, :u, 'Telenor dup', :p)",
    ]
    for statement in statements:
      async with refused(session) as refusal:
        await session.execute(text(statement), params)
      assert refusal.sqlstate == "23503", statement

  @behind_pin("files", "tests/pg/parties-substrate.pg.test.ts", "customers_individual_no_org_number refuses it")
  async def test_customers_and_suppliers_carry_a_nullable_party_id_that_clears_when_the_party_goes(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    party_id = await ensure_party(session, c.company_id, c.user_id, "Dustin Sverige AB", "5566661012")
    supplier = await value(
      session,
      "INSERT INTO public.suppliers (company_id, user_id, name, org_number, party_id) VALUES (:c, :u, 'Dustin Sverige AB', '556666-1012', :p) RETURNING id",
      c=c.company_id,
      u=c.user_id,
      p=party_id,
    )
    customer = await value(
      session,
      "INSERT INTO public.customers (company_id, user_id, name, org_number, party_id) VALUES (:c, :u, 'Dustin Sverige AB', '556666-1012', :p) RETURNING id",
      c=c.company_id,
      u=c.user_id,
      p=party_id,
    )
    linked = await value(
      session,
      "SELECT (SELECT count(*) FROM public.suppliers WHERE party_id = :p)::int + (SELECT count(*) FROM public.customers WHERE party_id = :p)::int AS n",
      p=party_id,
    )
    assert linked == 2

    await session.execute(text("DELETE FROM public.parties WHERE id = :p"), {"p": party_id})
    after = await one(
      session,
      "SELECT (SELECT party_id FROM public.suppliers WHERE id = :s) AS s, (SELECT party_id FROM public.customers WHERE id = :k) AS c",
      s=supplier,
      k=customer,
    )
    assert after == {"s": None, "c": None}
    companies = await one(
      session,
      "SELECT (SELECT company_id FROM public.suppliers WHERE id = :s) AS s, (SELECT company_id FROM public.customers WHERE id = :k) AS c",
      s=supplier,
      k=customer,
    )
    # SET NULL names party_id only: the role row keeps its company.
    assert companies == {"s": c.company_id, "c": c.company_id}


async def party(session: AsyncSession, party_id: Any) -> dict[str, Any] | None:
  return await one(session, "SELECT id, display_name, org_number, kind, status FROM public.parties WHERE id = :id", id=party_id)


async def count_parties(session: AsyncSession, c: Seeded) -> str:
  return await value(session, "SELECT count(*)::text AS n FROM public.parties WHERE company_id = :c", c=c.company_id)


class TestLinkPartyOnRoleWrite:
  async def test_gives_a_new_supplier_a_confirmed_party_keyed_on_its_org_number_and_reuses_it_for_a_customer_with_the_same_org(
    self, session: AsyncSession
  ) -> None:
    c = await seed_company(session)
    s = await value(
      session,
      "INSERT INTO public.suppliers (company_id, user_id, name, org_number) VALUES (:c, :u, 'Beijer Byggmaterial AB', '556430-0142') RETURNING party_id",
      c=c.company_id,
      u=c.user_id,
    )
    assert s
    p = await party(session, s)
    assert p is not None
    assert {k: p[k] for k in ("display_name", "org_number", "kind", "status")} == {
      "display_name": "Beijer Byggmaterial AB",
      "org_number": ORG,
      "kind": "company",
      "status": "confirmed",
    }

    k = await value(
      session,
      "INSERT INTO public.customers (company_id, user_id, name, org_number, customer_type) VALUES (:c, :u, 'Beijer Bygg', :o, 'swedish_business') RETURNING party_id",
      c=c.company_id,
      u=c.user_id,
      o=ORG,
    )
    assert k == s
    assert await count_parties(session, c) == "1"

  async def test_never_merges_on_name_two_suppliers_without_org_numbers_become_two_parties(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    for _ in range(2):
      await session.execute(text("INSERT INTO public.suppliers (company_id, user_id, name) VALUES (:c, :u, 'Fortnox')"), {"c": c.company_id, "u": c.user_id})
    assert await count_parties(session, c) == "2"

  @behind_pin("files", "tests/pg/party-role-link-trigger.pg.test.ts", "customers_individual_no_org_number refuses it")
  async def test_creates_a_person_party_without_any_number_for_a_private_customer(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    k = await value(
      session,
      """INSERT INTO public.customers (company_id, user_id, name, customer_type, personal_number, org_number)
         VALUES (:c, :u, 'Anna Andersson', 'individual', repeat('ab', 40), '19800101-1234') RETURNING party_id""",
      c=c.company_id,
      u=c.user_id,
    )
    p = await party(session, k)
    assert p is not None
    assert {f: p[f] for f in ("display_name", "org_number", "kind")} == {"display_name": "Anna Andersson", "org_number": None, "kind": "person"}
    leak = await value(
      session,
      "SELECT count(*)::text AS n FROM public.parties WHERE company_id = :c AND (org_number IS NOT NULL OR display_name ~ '[0-9]{6}')",
      c=c.company_id,
    )
    assert leak == "0"

  async def test_re_keys_when_the_org_number_changes_to_another_live_party_and_teaches_a_party_its_org_number(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    a = await one(
      session, "INSERT INTO public.suppliers (company_id, user_id, name) VALUES (:c, :u, 'Loopia') RETURNING id, party_id", c=c.company_id, u=c.user_id
    )
    assert (await party(session, a["party_id"]) or {})["org_number"] is None
    # The party learns the org number.
    await session.execute(text("UPDATE public.suppliers SET org_number = '556666-1012' WHERE id = :id"), {"id": a["id"]})
    assert await value(session, "SELECT party_id FROM public.suppliers WHERE id = :id", id=a["id"]) == a["party_id"]
    assert (await party(session, a["party_id"]) or {})["org_number"] == "5566661012"
    # A different org number that belongs to another live party moves the link.
    b = await value(
      session,
      "INSERT INTO public.suppliers (company_id, user_id, name, org_number) VALUES (:c, :u, 'Beijer', :o) RETURNING party_id",
      c=c.company_id,
      u=c.user_id,
      o=ORG,
    )
    await session.execute(text("UPDATE public.suppliers SET org_number = :o WHERE id = :id"), {"id": a["id"], "o": ORG})
    assert await value(session, "SELECT party_id FROM public.suppliers WHERE id = :id", id=a["id"]) == b

  async def test_leaves_a_nameless_row_unlinked_and_relinks_a_row_whose_party_id_was_cleared(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    s = await one(session, "INSERT INTO public.suppliers (company_id, user_id, name) VALUES (:c, :u, '') RETURNING id, party_id", c=c.company_id, u=c.user_id)
    assert s["party_id"] is None
    t = await one(
      session, "INSERT INTO public.suppliers (company_id, user_id, name) VALUES (:c, :u, 'Telia') RETURNING id, party_id", c=c.company_id, u=c.user_id
    )
    await session.execute(text("UPDATE public.suppliers SET party_id = NULL WHERE id = :id"), {"id": t["id"]})
    assert await value(session, "SELECT party_id FROM public.suppliers WHERE id = :id", id=t["id"])

  async def test_works_for_an_authenticated_member_writing_a_supplier_owned_by_a_colleague(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    # Accounted took any other auth.users row (falling back to the caller); a fresh database has none, so the
    # colleague is made here, or the case would test the caller writing their own row.
    colleague = await insert_user(session)
    async with as_user(session, c.user_id, c.company_id):
      inserted = await value(
        session,
        "INSERT INTO public.suppliers (company_id, user_id, name, org_number) VALUES (:c, :u, 'Skellefteå Plåt AB', :o) RETURNING party_id",
        c=c.company_id,
        u=colleague,
        o=ORG,
      )
    assert inserted
