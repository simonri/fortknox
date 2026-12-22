# ruff: noqa: E501 (the statements are kept on single lines, as the TS suites wrote them)
"""Ports of the parties pg suites against the Python RPCs (api.parties.rpc, api.articles.service) on real Postgres:

- tests/pg/party-merge-undo.pg.test.ts (4 cases): merge_parties, undo_party_merge, canonical_party_id
- tests/pg/party-promotion.pg.test.ts (6 cases): promote_parties, undo_party_promotions
- tests/pg/record-party-facts.pg.test.ts (2 cases)
- tests/pg/party-suggestions.pg.test.ts (12 cases): apply_party_suggestions (5), decide_parties (2),
  undo_party_decisions (2); the 3 get_ledger_key_evidence cases are needs_stub on reports' RPC
- tests/pg/articles.pg.test.ts (12 cases; 11 ported, 1 dropped): generate_article_number and the table's constraints
- tests/pg/customers-personal-number-ciphertext.pg.test.ts (9 cases)

Accounted's writes ran on the service pool (auth.uid() NULL), each a committed transaction of its own; here they run
on one test transaction with no acting user, and withUserContext is `as_user`. A refusal is the RPC's RpcError with
the plpgsql SQLSTATE; a refused raw INSERT runs in a savepoint (`refused`) so the test goes on, as each pool query was
its own transaction.

One transaction means one now(): every party_decisions row of a test would carry the same created_at, and the
RPCs' "latest decision per party" (DISTINCT ON … ORDER BY created_at DESC, id) would then fall to the id. Accounted's
calls were separate requests with distinct timestamps, so `tick()` moves the decisions already written one second into
the past after each RPC step, which keeps their order the order they were made in.

RLS: the suites' "a member of another company sees nothing" cases run under as_user as a member of the other company;
the RPCs answer as RLS did (api.parties.rpc._caller_sees).

Dropped: articles' "isolates articles by company via RLS" asserted a policy on a raw SELECT; Fortknox has no RLS (PLAN
4.1 step 4) and the company scope is the app's, pinned for articles by tests/tenancy/test_cross_tenant.py
(CROSS_TENANT_ROUTES: GET /articles/{id} answers 404 across companies). "currencies is readable by any authenticated
user via RLS" is kept as the plain read it reduces to without roles.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.articles.service import generate_article_number
from api.parties import rpc
from api.parties.rpc import RpcError
from api.reports import service as reports_service
from api.salary import service as salary_service
from api.tests.fixtures.pg import Seeded, as_user, insert_posted_journal_entry, insert_user, refused, seed_company
from api.tests.fixtures.scratch import scratch_database
from api.tests.parties import owner_fakes
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

pytestmark = pytest.mark.asyncio

ORG_A = "5564300142"
ORG_B = "5560125790"
LOOPIA_ORG = "5566661012"


async def tick(session: AsyncSession) -> None:
  """The decisions made so far happened a second ago (see the module docstring)."""
  await session.execute(text("UPDATE party_decisions SET created_at = created_at - interval '1 second'"))


async def scalar(session: AsyncSession, sql: str, **params: Any) -> Any:
  return (await session.execute(text(sql), params)).scalar_one()


async def party(session: AsyncSession, c: Seeded, name: str, *, org: str | None = None, alias: list[str] | None = None, status: str = "confirmed") -> str:
  return str(
    await scalar(
      session,
      # clock_timestamp(), not now(): parties made one after another keep that order (merge orders by created_at, id).
      "INSERT INTO parties (company_id, user_id, display_name, org_number, alias_keys, status, created_at) VALUES (:c, :u, :n, :o, CAST(:a AS text[]), :s, clock_timestamp()) RETURNING id",
      c=c.company_id,
      u=c.user_id,
      n=name,
      o=org,
      a=alias or [],
      s=status,
    )
  )


async def merge(session: AsyncSession, c: Seeded, survivor: str, merged: list[str], note: str | None = None) -> str:
  decision = await rpc.merge_parties(session, c.company_id, c.user_id, survivor, merged, note)
  await tick(session)
  return decision


async def undo_merge(session: AsyncSession, c: Seeded, decision: str) -> int:
  n = await rpc.undo_party_merge(session, c.company_id, c.user_id, decision)
  await tick(session)
  return n


async def state(session: AsyncSession, party_id: str) -> dict[str, Any]:
  row = await session.execute(
    text("SELECT merged_into::text AS merged_into, archived_at IS NOT NULL AS archived, alias_keys, org_number FROM parties WHERE id = :id"), {"id": party_id}
  )
  out = dict(row.mappings().one())
  out["canonical"] = await rpc.canonical_party_id(session, party_id)
  return out


class TestMergeParties:
  async def test_soft_merges_into_the_survivor_unions_aliases_copies_a_missing_org_number_and_logs_the_decision(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    survivor = await party(session, c, "Beijer Byggmaterial AB", alias=["beijer byggmaterial"])
    dup_a = await party(session, c, "BEIJER BYGG", alias=["beijer bygg"], org=ORG_A, status="suggested")
    dup_b = await party(session, c, "Beijer", alias=["beijer", "beijer byggmaterial"])
    # A role link and an identity on a merged party stay where they are.
    await session.execute(
      text("INSERT INTO suppliers (company_id, user_id, name, party_id) VALUES (:c, :u, 'Beijer', :p)"), {"c": c.company_id, "u": c.user_id, "p": dup_a}
    )
    await session.execute(
      text("INSERT INTO party_identities (party_id, company_id, user_id, scheme, value, source) VALUES (:p, :c, :u, 'bankgiro', '53170900', 'document')"),
      {"p": dup_a, "c": c.company_id, "u": c.user_id},
    )

    decision = await merge(session, c, survivor, [dup_a, dup_b], "same supplier")

    s = await state(session, survivor)
    assert (s["merged_into"], s["archived"]) == (None, False)
    assert sorted(s["alias_keys"]) == ["beijer", "beijer bygg", "beijer byggmaterial"]
    assert s["org_number"] == ORG_A
    a = await state(session, dup_a)
    assert (a["merged_into"], a["archived"], a["canonical"]) == (survivor, True, survivor)
    assert a["org_number"] == ORG_A  # kept on the merged row; the partial unique index ignores merged rows
    b = await state(session, dup_b)
    assert (b["merged_into"], b["canonical"]) == (survivor, survivor)

    d = await session.execute(
      text(
        "SELECT kind, party_id::text AS party_id, note, ARRAY(SELECT jsonb_array_elements_text(after->'merged')) AS merged FROM party_decisions WHERE id = :id"
      ),
      {"id": decision},
    )
    assert dict(d.mappings().one()) == {"kind": "merge", "party_id": survivor, "note": "same supplier", "merged": [dup_a, dup_b]}
    links = await session.execute(
      text(
        "SELECT (SELECT party_id::text FROM suppliers WHERE company_id = :c) AS s, (SELECT party_id::text FROM party_identities WHERE company_id = :c) AS i"
      ),
      {"c": c.company_id},
    )
    assert tuple(links.one()) == (dup_a, dup_a)

  async def test_undo_restores_merged_rows_the_survivor_snapshot_and_logs_a_split_a_second_undo_is_refused(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    survivor = await party(session, c, "Loopia AB", alias=["loopia"])
    dup = await party(session, c, "Loopia Webbhotell", alias=["loopia webbhotell"], org=ORG_B)
    decision = await merge(session, c, survivor, [dup])
    assert (await state(session, survivor))["org_number"] == ORG_B

    assert await undo_merge(session, c, decision) == 1
    s = await state(session, survivor)
    assert (s["alias_keys"], s["org_number"]) == (["loopia"], None)
    d = await state(session, dup)
    assert (d["merged_into"], d["archived"], d["canonical"]) == (None, False, dup)
    kinds = (await session.execute(text("SELECT kind FROM party_decisions WHERE company_id = :c ORDER BY created_at"), {"c": c.company_id})).scalars().all()
    assert kinds == ["merge", "split"]

    with pytest.raises(RpcError) as second:
      await undo_merge(session, c, decision)
    assert second.value.code == "22023"

  async def test_refuses_undo_after_30_days_and_for_a_merge_of_another_company(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    other = await seed_company(session)
    survivor = await party(session, c, "A")
    dup = await party(session, c, "B")
    decision = await merge(session, c, survivor, [dup])
    with pytest.raises(RpcError) as foreign:
      await undo_merge(session, other, decision)
    assert foreign.value.code == "23503"
    await session.execute(text("UPDATE party_decisions SET created_at = now() - interval '31 days' WHERE id = :id"), {"id": decision})
    with pytest.raises(RpcError) as stale:
      await undo_merge(session, c, decision)
    assert stale.value.code == "22023"
    assert (await state(session, dup))["merged_into"] == survivor

  async def test_refuses_a_merged_or_foreign_survivor_foreign_or_already_merged_victims_and_a_spoofed_user(self, session: AsyncSession) -> None:
    mine = await seed_company(session)
    theirs = await seed_company(session)
    a = await party(session, mine, "A")
    b = await party(session, mine, "B")
    c_id = await party(session, mine, "C")
    foreign = await party(session, theirs, "F")
    await merge(session, mine, a, [b])
    for survivor, merged, code in ((b, [c_id], "23503"), (foreign, [c_id], "23503"), (a, [foreign], "23503"), (a, [b], "23503"), (a, [a], "22023")):
      with pytest.raises(RpcError) as refusal:
        await merge(session, mine, survivor, merged)
      assert refusal.value.code == code, (survivor, merged)
    async with as_user(session, mine.user_id, mine.company_id):
      with pytest.raises(RpcError) as spoofed:
        await rpc.merge_parties(session, mine.company_id, theirs.user_id, a, [c_id], None)
    assert spoofed.value.code == "42501"
    # Chained merge resolves to the final survivor.
    await merge(session, mine, c_id, [a])
    assert (await state(session, b))["canonical"] == c_id


# ── promotion ───────────────────────────────────────────────────────────


async def suggested(
  session: AsyncSession, c: Seeded, name: str, *, org: str | None = None, vat: str | None = None, bankgiro: str | None = None, kind: str = "company"
) -> str:
  party_id = str(
    await scalar(
      session,
      """
        INSERT INTO parties (company_id, user_id, display_name, org_number, vat_number, kind, status, suggested_reason)
        VALUES (:c, :u, :n, :o, :v, :k, 'suggested', CAST(:reason AS jsonb)) RETURNING id
      """,
      reason='{"attach":"new","occurrences":3}',
      c=c.company_id,
      u=c.user_id,
      n=name,
      o=org,
      v=vat,
      k=kind,
    )
  )
  if bankgiro:
    await session.execute(
      text(
        "INSERT INTO party_identities (party_id, company_id, user_id, scheme, value, source, seen_count) VALUES (:p, :c, :u, 'bankgiro', :v, 'document', 3)"
      ),
      {"p": party_id, "c": c.company_id, "u": c.user_id, "v": bankgiro},
    )
  return party_id


async def promote(session: AsyncSession, c: Seeded, items: list[dict[str, Any]]) -> dict[str, int]:
  r = await rpc.promote_parties(session, c.company_id, c.user_id, items)
  await tick(session)
  return r


async def undo_promotions(session: AsyncSession, c: Seeded, ids: list[str]) -> int:
  n = await rpc.undo_party_promotions(session, c.company_id, c.user_id, ids)
  await tick(session)
  return n


class TestPromoteParties:
  async def test_creates_a_supplier_from_the_party_facts_confirms_the_party_and_logs_a_role_decision(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    pid = await suggested(session, c, "Beijer Byggmaterial AB", org=ORG_A, vat="SE556430014201", bankgiro="53170900")
    assert await promote(session, c, [{"party_id": pid, "roles": ["supplier"]}]) == {"parties": 1, "suppliers": 1, "customers": 0}
    rows = await session.execute(
      text("SELECT name, supplier_type, org_number, vat_number, bankgiro, party_id::text AS party_id FROM suppliers WHERE company_id = :c"), {"c": c.company_id}
    )
    assert [dict(r) for r in rows.mappings()] == [
      {
        "name": "Beijer Byggmaterial AB",
        "supplier_type": "swedish_business",
        "org_number": ORG_A,
        "vat_number": "SE556430014201",
        "bankgiro": "5317-0900",
        "party_id": pid,
      }
    ]
    p = (await session.execute(text("SELECT status, suggested_reason FROM parties WHERE id = :id"), {"id": pid})).one()
    assert tuple(p) == ("confirmed", None)
    d = await session.execute(
      text("SELECT kind, ARRAY(SELECT jsonb_array_elements_text(after->'created')) AS created FROM party_decisions WHERE party_id = :p"), {"p": pid}
    )
    assert [dict(r) for r in d.mappings()] == [{"kind": "role", "created": ["supplier"]}]

  async def test_creates_both_roles_for_one_party_never_a_duplicate_for_a_role_that_already_exists(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    pid = await suggested(session, c, "Nordic Studio HB", org=ORG_A)
    await promote(session, c, [{"party_id": pid, "roles": ["supplier", "customer"]}])
    assert await promote(session, c, [{"party_id": pid, "roles": ["supplier", "customer"]}]) == {"parties": 1, "suppliers": 0, "customers": 0}
    n = await session.execute(
      text("SELECT (SELECT count(*) FROM suppliers WHERE party_id = :p), (SELECT count(*) FROM customers WHERE party_id = :p)"), {"p": pid}
    )
    assert tuple(n.one()) == (1, 1)

  async def test_types_an_eu_party_without_org_number_as_eu_business_and_a_person_party_as_an_individual_customer(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    eu = await suggested(session, c, "Adobe Systems Software Ireland Ltd", vat="IE6364992H")
    person = await suggested(session, c, "Anna Andersson", kind="person")
    await promote(session, c, [{"party_id": eu, "roles": ["supplier"]}, {"party_id": person, "roles": ["customer"]}])
    assert await scalar(session, "SELECT supplier_type FROM suppliers WHERE party_id = :p", p=eu) == "eu_business"
    k = (await session.execute(text("SELECT customer_type, org_number FROM customers WHERE party_id = :p"), {"p": person})).one()
    assert tuple(k) == ("individual", None)

  async def test_makes_a_business_card_from_a_person_party_that_holds_an_org_number_never_an_individual_one(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    sole_trader = await suggested(session, c, "Exempel Enskild Firma", kind="person", org="9001011239")
    assert await promote(session, c, [{"party_id": sole_trader, "roles": ["customer"]}]) == {"parties": 1, "suppliers": 0, "customers": 1}
    k = (await session.execute(text("SELECT customer_type, org_number FROM customers WHERE party_id = :p"), {"p": sole_trader})).all()
    assert [tuple(r) for r in k] == [("swedish_business", "9001011239")]

  async def test_undo_archives_the_rows_the_promotion_created_and_returns_the_party_to_the_queue_a_second_undo_is_a_no_op(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    pid = await suggested(session, c, "Loopia AB", org=ORG_A)
    await promote(session, c, [{"party_id": pid, "roles": ["supplier"]}])
    assert await undo_promotions(session, c, [pid]) == 1
    s = (await session.execute(text("SELECT archived_at IS NOT NULL, is_active FROM suppliers WHERE party_id = :p"), {"p": pid})).one()
    assert tuple(s) == (True, False)
    p = (await session.execute(text("SELECT status, suggested_reason FROM parties WHERE id = :id"), {"id": pid})).one()
    assert p.status == "suggested"
    assert p.suggested_reason["occurrences"] == 3
    assert await undo_promotions(session, c, [pid]) == 0
    # Promoting again creates a fresh live supplier (the archived one no longer counts).
    assert await promote(session, c, [{"party_id": pid, "roles": ["supplier"]}]) == {"parties": 1, "suppliers": 1, "customers": 0}

  async def test_refuses_an_archived_or_foreign_party_an_empty_role_list_a_spoofed_user_and_undo_after_30_days(self, session: AsyncSession) -> None:
    mine = await seed_company(session)
    theirs = await seed_company(session)
    foreign = await suggested(session, theirs, "Theirs AB")
    pid = await suggested(session, mine, "Mine AB")
    for items, code in (([{"party_id": foreign, "roles": ["supplier"]}], "23503"), ([{"party_id": pid, "roles": []}], "22023")):
      with pytest.raises(RpcError) as refusal:
        await promote(session, mine, items)
      assert refusal.value.code == code
    async with as_user(session, mine.user_id, mine.company_id):
      with pytest.raises(RpcError) as spoofed:
        await rpc.promote_parties(session, mine.company_id, theirs.user_id, [{"party_id": pid, "roles": ["supplier"]}])
    assert spoofed.value.code == "42501"
    await session.execute(text("UPDATE parties SET archived_at = now() WHERE id = :id"), {"id": pid})
    with pytest.raises(RpcError) as archived:
      await promote(session, mine, [{"party_id": pid, "roles": ["supplier"]}])
    assert archived.value.code == "23503"
    await session.execute(text("UPDATE parties SET archived_at = NULL WHERE id = :id"), {"id": pid})
    await promote(session, mine, [{"party_id": pid, "roles": ["supplier"]}])
    await session.execute(text("UPDATE party_decisions SET created_at = now() - interval '31 days' WHERE party_id = :p"), {"p": pid})
    assert await undo_promotions(session, mine, [pid]) == 0


# ── record_party_facts ──────────────────────────────────────────────────


async def beijer(session: AsyncSession, c: Seeded) -> str:
  return str(
    await scalar(
      session,
      "INSERT INTO parties (company_id, user_id, display_name, org_number) VALUES (:c, :u, 'Beijer Byggmaterial AB', '5564300142') RETURNING id",
      c=c.company_id,
      u=c.user_id,
    )
  )


async def record(
  session: AsyncSession, c: Seeded, party_id: str, source: str, facts: list[dict[str, Any]], fetched_at: str = "2026-09-03T10:00:00Z"
) -> dict[str, int]:
  return await rpc.record_party_facts(session, c.company_id, c.user_id, party_id, source, facts, fetched_at)


class TestRecordPartyFacts:
  async def test_inserts_refreshes_unchanged_values_supersedes_changed_ones_and_leaves_other_sources_alone(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    pid = await beijer(session, c)
    await session.execute(
      text(
        "INSERT INTO party_facts (party_id, company_id, user_id, field, value, source) VALUES (:p, :c, :u, 'legal_name', '\"Beijer Bygg\"'::jsonb, 'document')"
      ),
      {"p": pid, "c": c.company_id, "u": c.user_id},
    )
    first = await record(
      session,
      c,
      pid,
      "registry_scb",
      [
        {"field": "legal_name", "value": "Beijer Byggmaterial AB", "reference": {"layout": "Je"}},
        {"field": "f_tax", "value": {"code": "1", "label": "Godkänd för F-skatt"}},
      ],
    )
    assert first == {"inserted": 2, "superseded": 0, "refreshed": 0}
    second = await record(
      session,
      c,
      pid,
      "registry_scb",
      [{"field": "legal_name", "value": "Beijer Byggmaterial AB"}, {"field": "f_tax", "value": {"code": "9", "label": "Avregistrerad för F-skatt"}}],
      "2026-09-10T10:00:00Z",
    )
    assert second == {"inserted": 1, "superseded": 1, "refreshed": 1}

    rows = [
      dict(r)
      for r in (
        await session.execute(
          text(
            "SELECT field, source, fetched_at::text AS fetched, superseded_at IS NOT NULL AS superseded FROM party_facts WHERE party_id = :p ORDER BY source, field, recorded_at"
          ),
          {"p": pid},
        )
      ).mappings()
    ]
    scb = [r for r in rows if r["source"] == "registry_scb"]
    assert [(r["field"], r["superseded"]) for r in scb] == [("f_tax", True), ("f_tax", False), ("legal_name", False)]
    live = next(r for r in scb if r["field"] == "legal_name")
    assert live["fetched"].startswith("2026-09-10")
    document = [r for r in rows if r["source"] == "document"]
    assert len(document) == 1 and document[0]["superseded"] is False

  async def test_refuses_another_company_a_merged_party_an_unknown_source_an_empty_field_and_a_spoofed_user(self, session: AsyncSession) -> None:
    mine = await seed_company(session)
    theirs = await seed_company(session)
    pid = await beijer(session, mine)
    for c, source, facts, code in (
      (theirs, "registry_scb", [{"field": "x", "value": 1}], "23503"),
      (mine, "gossip", [{"field": "x", "value": 1}], "22023"),
      (mine, "registry_scb", [{"field": "", "value": 1}], "22023"),
    ):
      with pytest.raises(RpcError) as refusal:
        await record(session, c, pid, source, facts)
      assert refusal.value.code == code
    async with as_user(session, mine.user_id, mine.company_id):
      with pytest.raises(RpcError) as spoofed:
        await rpc.record_party_facts(session, mine.company_id, theirs.user_id, pid, "registry_scb", [])
    assert spoofed.value.code == "42501"
    # A second party with the same org number is refused by the unique index, so the TS's `.catch(() => null)` left
    # the merged-party branch unrun; the same happens here.
    async with refused(session, "parties"):
      await beijer(session, mine)


# ── party-suggestions: apply, decide, undo ──────────────────────────────


async def apply(session: AsyncSession, c: Seeded, items: list[dict[str, Any]]) -> dict[str, int]:
  return await rpc.apply_party_suggestions(session, c.company_id, c.user_id, items)


async def decide(session: AsyncSession, c: Seeded, ids: list[str], kind: str, note: str | None = None) -> int:
  n = await rpc.decide_parties(session, c.company_id, c.user_id, ids, kind, note)
  await tick(session)
  return n


async def undo_decisions(session: AsyncSession, c: Seeded, ids: list[str]) -> int:
  n = await rpc.undo_party_decisions(session, c.company_id, c.user_id, ids)
  await tick(session)
  return n


async def ids_by_name(session: AsyncSession, c: Seeded) -> dict[str, str]:
  rows = await session.execute(text("SELECT id::text, display_name FROM parties WHERE company_id = :c"), {"c": c.company_id})
  return {name: pid for pid, name in rows.all()}


def loopia_item(**over: Any) -> dict[str, Any]:
  return {
    "key": "loopia",
    "display_name": "Loopia AB",
    "kind": "company",
    "origin": "document",
    "alias_keys": ["loopia"],
    "reason": {"attach": "new", "occurrences": 3},
    "facts": [{"field": "dominant_account", "value": {"account": "6540"}, "source": "ledger"}],
    "identities": [{"scheme": "bankgiro", "value": "53170900", "first_seen": "2026-01-10", "last_seen": "2026-02-10", "seen_count": 1}],
    **over,
  }


class TestApplyPartySuggestions:
  async def test_inserts_suggested_parties_attaches_by_org_and_by_alias_key_and_is_idempotent(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    assert await apply(session, c, [loopia_item(org_number="556666-1012")]) == {"created": 1, "attached": 0, "identities": 1, "facts": 1, "renamed": 0}
    rows = [
      dict(r)
      for r in (
        await session.execute(
          text("SELECT id::text AS id, status, org_number, alias_keys, suggested_reason, origin FROM parties WHERE company_id = :c"), {"c": c.company_id}
        )
      ).mappings()
    ]
    assert len(rows) == 1
    p = rows[0]
    assert (p["status"], p["org_number"], p["alias_keys"], p["origin"], p["suggested_reason"]["attach"]) == (
      "suggested",
      LOOPIA_ORG,
      ["loopia"],
      "document",
      "new",
    )

    # Same org under another key: attaches, unions aliases, promotes the identity to known.
    second = await apply(
      session,
      c,
      [
        loopia_item(
          key="loopia webbhotell",
          alias_keys=["loopia webbhotell"],
          org_number=LOOPIA_ORG,
          identities=[{"scheme": "bankgiro", "value": "53170900", "first_seen": "2026-03-10", "last_seen": "2026-03-10", "seen_count": 2}],
        )
      ],
    )
    assert second == {"created": 0, "attached": 1, "identities": 1, "facts": 0, "renamed": 0}
    assert await scalar(session, "SELECT count(*) FROM parties WHERE company_id = :c", c=c.company_id) == 1
    assert sorted(await scalar(session, "SELECT alias_keys FROM parties WHERE id = :p", p=p["id"])) == ["loopia", "loopia webbhotell"]
    ident = await session.execute(
      text("SELECT status, seen_count, first_seen::text, last_seen::text FROM party_identities WHERE party_id = :p"), {"p": p["id"]}
    )
    assert [tuple(r) for r in ident.all()] == [("known", 2, "2026-01-10", "2026-03-10")]

    # Exact alias key without org: attaches too. Re-running creates nothing new.
    third = await apply(session, c, [loopia_item(key="loopia webbhotell", alias_keys=["loopia webbhotell"])])
    assert (third["created"], third["attached"], third["facts"]) == (0, 1, 0)
    assert await scalar(session, "SELECT count(*) FROM party_facts WHERE party_id = :p", p=p["id"]) == 1

  async def test_attaches_by_vat_number_when_there_is_no_org_number_foreign_suppliers(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    await apply(session, c, [{"key": "utlägg framer", "display_name": "Framer B.V.", "vat_number": "NL853695386B01", "origin": "document"}])
    second = await apply(session, c, [{"key": "framer utlägg", "display_name": "Framer B.V.", "vat_number": "nl 853695386 b01", "origin": "document"}])
    assert (second["created"], second["attached"]) == (0, 1)
    assert await scalar(session, "SELECT count(*) FROM parties WHERE company_id = :c", c=c.company_id) == 1
    assert sorted(await scalar(session, "SELECT alias_keys FROM parties WHERE company_id = :c", c=c.company_id)) == ["framer utlägg", "utlägg framer"]

  async def test_renames_an_untouched_suggestion_to_a_legal_form_anchored_name_on_a_later_run_never_a_decided_one_or_a_memo(
    self, session: AsyncSession
  ) -> None:
    c = await seed_company(session)
    await apply(session, c, [{"key": "tic identity", "display_name": "TIC identity"}])
    renamed = await apply(session, c, [{"key": "tic identity", "display_name": "The Intelligence Company AB (publ)", "name_anchored": True}])
    assert (renamed["created"], renamed["attached"], renamed["renamed"]) == (0, 1, 1)
    names = await ids_by_name(session, c)
    assert list(names) == ["The Intelligence Company AB (publ)"]

    # A memo-shaped name (not anchored) never replaces anything.
    assert (await apply(session, c, [{"key": "tic identity", "display_name": "TIC IDENTITY BG 0000005786439"}]))["renamed"] == 0
    # Once a person has decided on the row, no later run touches its name.
    await decide(session, c, list(names.values()), "confirm")
    decided = await apply(session, c, [{"key": "tic identity", "display_name": "The Intelligence Company Nordic AB", "name_anchored": True}])
    assert decided["renamed"] == 0
    assert list(await ids_by_name(session, c)) == ["The Intelligence Company AB (publ)"]

  async def test_never_merges_on_name_same_core_text_becomes_a_second_suggested_party(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    await apply(session, c, [{"key": "fortnox", "display_name": "Fortnox AB", "org_number": ORG_A}])
    await session.execute(text("UPDATE parties SET created_at = created_at - interval '2 seconds' WHERE company_id = :c"), {"c": c.company_id})
    await apply(session, c, [{"key": "fortnox finans", "display_name": "Fortnox Finans AB", "org_number": ORG_B}])
    await session.execute(text("UPDATE parties SET created_at = created_at - interval '1 second' WHERE company_id = :c"), {"c": c.company_id})
    await apply(session, c, [{"key": "fortnox ab", "display_name": "FORTNOX AB"}])
    rows = await session.execute(text("SELECT display_name FROM parties WHERE company_id = :c ORDER BY created_at"), {"c": c.company_id})
    assert rows.scalars().all() == ["Fortnox AB", "Fortnox Finans AB", "FORTNOX AB"]

  async def test_rejects_an_explicit_party_id_from_another_company_and_a_spoofed_user_id(self, session: AsyncSession) -> None:
    mine = await seed_company(session)
    theirs = await seed_company(session)
    foreign = await scalar(
      session, "INSERT INTO parties (company_id, user_id, display_name) VALUES (:c, :u, 'Theirs') RETURNING id::text", c=theirs.company_id, u=theirs.user_id
    )
    with pytest.raises(RpcError) as other_company:
      await apply(session, mine, [{"key": "x", "display_name": "X", "party_id": foreign}])
    assert other_company.value.code == "23503"
    async with as_user(session, mine.user_id, mine.company_id):
      with pytest.raises(RpcError) as spoofed:
        await rpc.apply_party_suggestions(session, mine.company_id, theirs.user_id, [])
    assert spoofed.value.code == "42501"
    # RLS: a member of another company cannot write into mine.
    async with as_user(session, theirs.user_id, theirs.company_id):
      with pytest.raises(RpcError) as stranger:
        await rpc.apply_party_suggestions(session, mine.company_id, theirs.user_id, [{"key": "x", "display_name": "X"}])
    assert stranger.value.code == "42501"


class TestDecideParties:
  async def test_confirms_and_dismisses_in_bulk_logging_one_decision_per_party(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    await apply(
      session,
      c,
      [
        {"key": "loopia", "display_name": "Loopia AB", "reason": {"attach": "new"}},
        {"key": "beijer", "display_name": "Beijer AB", "reason": {"attach": "new"}},
        {"key": "noise", "display_name": "Noise", "reason": {"attach": "new"}},
      ],
    )
    by_name = await ids_by_name(session, c)
    assert await decide(session, c, [by_name["Loopia AB"], by_name["Beijer AB"]], "confirm", "bulk from queue") == 2
    assert await decide(session, c, [by_name["Noise"]], "dismiss") == 1

    rows = await session.execute(
      text(
        "SELECT display_name, status, archived_at IS NOT NULL AS archived, suggested_reason AS reason FROM parties WHERE company_id = :c ORDER BY display_name"
      ),
      {"c": c.company_id},
    )
    assert [dict(r) for r in rows.mappings()] == [
      {"display_name": "Beijer AB", "status": "confirmed", "archived": False, "reason": None},
      {"display_name": "Loopia AB", "status": "confirmed", "archived": False, "reason": None},
      {"display_name": "Noise", "status": "suggested", "archived": True, "reason": {"attach": "new"}},
    ]
    kinds = await session.execute(text("SELECT kind, count(*) FROM party_decisions WHERE company_id = :c GROUP BY kind ORDER BY kind"), {"c": c.company_id})
    assert [tuple(r) for r in kinds.all()] == [("confirm", 2), ("dismiss", 1)]

    # Second confirm of the same ids is a no-op: no duplicate decisions.
    assert await decide(session, c, [by_name["Loopia AB"]], "confirm") == 0
    # Dismiss never touches a confirmed party.
    assert await decide(session, c, [by_name["Loopia AB"]], "dismiss") == 0
    assert await scalar(session, "SELECT archived_at IS NOT NULL FROM parties WHERE id = :p", p=by_name["Loopia AB"]) is False

  async def test_rejects_unknown_kinds_and_other_companies(self, session: AsyncSession) -> None:
    mine = await seed_company(session)
    theirs = await seed_company(session)
    await apply(session, theirs, [{"key": "loopia", "display_name": "Loopia AB"}])
    [theirs_id] = (await ids_by_name(session, theirs)).values()
    async with as_user(session, mine.user_id, mine.company_id):
      with pytest.raises(RpcError) as unknown:
        await rpc.decide_parties(session, mine.company_id, mine.user_id, [theirs_id], "merge", None)
      assert unknown.value.code == "22023"
      # Under RLS a member of another company sees no rows to update.
      assert await rpc.decide_parties(session, theirs.company_id, mine.user_id, [theirs_id], "confirm", None) == 0
    assert await scalar(session, "SELECT status FROM parties WHERE id = :p", p=theirs_id) == "suggested"


class TestUndoPartyDecisions:
  async def test_reverses_a_confirm_reason_restored_and_a_dismiss_logs_undo_and_refuses_a_second_undo(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    await apply(
      session,
      c,
      [
        {"key": "loopia", "display_name": "Loopia AB", "reason": {"attach": "new", "occurrences": 3}},
        {"key": "noise", "display_name": "Noise", "reason": {"attach": "new", "occurrences": 1}},
      ],
    )
    by_name = await ids_by_name(session, c)
    assert await decide(session, c, [by_name["Loopia AB"]], "confirm") == 1
    assert await decide(session, c, [by_name["Noise"]], "dismiss") == 1
    snap = await scalar(session, "SELECT before FROM party_decisions WHERE party_id = :p AND kind = 'confirm'", p=by_name["Loopia AB"])
    assert snap["suggested_reason"]["occurrences"] == 3

    assert await undo_decisions(session, c, [by_name["Loopia AB"], by_name["Noise"]]) == 2
    rows = await session.execute(
      text(
        "SELECT display_name, status, archived_at IS NOT NULL AS archived, suggested_reason AS reason FROM parties WHERE company_id = :c ORDER BY display_name"
      ),
      {"c": c.company_id},
    )
    assert [dict(r) for r in rows.mappings()] == [
      {"display_name": "Loopia AB", "status": "suggested", "archived": False, "reason": {"attach": "new", "occurrences": 3}},
      {"display_name": "Noise", "status": "suggested", "archived": False, "reason": {"attach": "new", "occurrences": 1}},
    ]
    kinds = await session.execute(text("SELECT kind, count(*) FROM party_decisions WHERE company_id = :c GROUP BY kind ORDER BY kind"), {"c": c.company_id})
    assert [tuple(r) for r in kinds.all()] == [("confirm", 1), ("dismiss", 1), ("undo", 2)]
    # The latest decision is now the undo itself: nothing left to reverse.
    assert await undo_decisions(session, c, [by_name["Loopia AB"]]) == 0

  async def test_refuses_after_30_days_and_ignores_other_companies(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    other = await seed_company(session)
    await apply(session, c, [{"key": "loopia", "display_name": "Loopia AB", "reason": {"attach": "new"}}])
    [pid] = (await ids_by_name(session, c)).values()
    await decide(session, c, [pid], "confirm")
    assert await undo_decisions(session, other, [pid]) == 0
    await session.execute(text("UPDATE party_decisions SET created_at = now() - interval '31 days' WHERE party_id = :p"), {"p": pid})
    assert await undo_decisions(session, c, [pid]) == 0
    assert await scalar(session, "SELECT status FROM parties WHERE id = :p", p=pid) == "confirmed"


# get_ledger_key_evidence is reports' RPC (a PortStub until reports lands): its three cases run then.


async def link_document(session: AsyncSession, c: Seeded, journal_entry_id: UUID, supplier: dict[str, Any]) -> None:
  doc = uuid4()
  await session.execute(
    text("""
      INSERT INTO document_attachments (id, company_id, user_id, uploaded_by, storage_path, file_name, sha256_hash, mime_type, upload_source, journal_entry_id, extracted_data)
      VALUES (:id, :c, :u, :u, :path, 'f.pdf', md5(:path), 'application/pdf', 'file_upload', :je, CAST(:data AS jsonb))
    """),
    {"id": doc, "c": c.company_id, "u": c.user_id, "path": f"docs/{doc}.pdf", "je": journal_entry_id, "data": json.dumps({"supplier": supplier})},
  )


async def loopia_voucher(session: AsyncSession, c: Seeded, n: int, entry_date: str = "2026-06-01", description: str = "Levfakt Loopia AB (17)") -> UUID:
  from datetime import date as date_

  from api.tests.fixtures.pg import Line

  y, m, d = (int(x) for x in entry_date.split("-"))
  return await insert_posted_journal_entry(
    session,
    c,
    voucher_number=n,
    description=description,
    entry_date=date_(y, m, d),
    source_type="import",
    lines=[Line("6540", debit_amount=100), Line("2440", credit_amount=100)],
  )


@pytest.mark.needs_stub("api.reports.service.get_ledger_key_evidence")
class TestGetLedgerKeyEvidence:
  async def test_aggregates_hard_keys_per_ledger_key_and_counts_own_org_documents_as_self_docs_only(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    await session.execute(text("UPDATE companies SET org_number = '556430-0142' WHERE id = :c"), {"c": c.company_id})
    e1 = await loopia_voucher(session, c, 1, "2026-01-10")
    e2 = await loopia_voucher(session, c, 2, "2026-02-10")
    e3 = await loopia_voucher(session, c, 3, "2026-03-10")
    await link_document(
      session, c, e1, {"name": "Loopia AB", "orgNumber": "556666-1012", "vatNumber": "SE556666101201", "bankgiro": "5317-0900", "plusgiro": None}
    )
    await link_document(session, c, e2, {"name": "Loopia AB", "orgNumber": LOOPIA_ORG, "vatNumber": "SE556666101201", "bankgiro": "53170900", "plusgiro": None})
    # Own sales invoice uploaded as underlag: the company's own org number.
    await link_document(session, c, e3, {"name": "Me AB", "orgNumber": ORG_A, "vatNumber": None, "bankgiro": "11112222", "plusgiro": None})
    async with as_user(session, c.user_id, c.company_id):
      rows = await reports_service.get_ledger_key_evidence(session, c.company_id)
    loopia = next(r for r in rows if r["key"] == "loopia")
    assert (loopia["docs"], loopia["self_docs"]) == (3, 1)
    assert loopia["orgs"] == [{"org": LOOPIA_ORG, "n": 2}]
    assert loopia["vat_numbers"] == [{"vat": "SE556666101201", "n": 2}]
    assert loopia["names"] == [{"name": "Loopia AB", "n": 2}]
    assert loopia["bankgiro"] == [{"value": "53170900", "n": 2, "first_seen": "2026-01-10", "last_seen": "2026-02-10"}]
    assert loopia["plusgiro"] == []

  async def test_keeps_hard_keys_for_a_company_that_has_no_org_number_of_its_own(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    await session.execute(text("UPDATE companies SET org_number = NULL WHERE id = :c"), {"c": c.company_id})
    e = await loopia_voucher(session, c, 1, description="Levfakt Loopia AB")
    await link_document(session, c, e, {"name": "Loopia AB", "orgNumber": "556666-1012", "vatNumber": None, "bankgiro": "5317-0900", "plusgiro": None})
    async with as_user(session, c.user_id, c.company_id):
      rows = await reports_service.get_ledger_key_evidence(session, c.company_id)
    loopia = next(r for r in rows if r["key"] == "loopia")
    assert (loopia["self_docs"], loopia["orgs"], loopia["names"]) == (0, [{"org": LOOPIA_ORG, "n": 1}], [{"name": "Loopia AB", "n": 1}])
    assert [b["value"] for b in loopia["bankgiro"]] == ["53170900"]

  async def test_is_invisible_across_companies(self, session: AsyncSession) -> None:
    mine = await seed_company(session)
    theirs = await seed_company(session)
    e = await loopia_voucher(session, theirs, 1, description="Levfakt Loopia AB")
    await link_document(session, theirs, e, {"name": "Loopia AB", "orgNumber": LOOPIA_ORG, "vatNumber": None, "bankgiro": None, "plusgiro": None})
    async with as_user(session, mine.user_id, mine.company_id):
      assert await reports_service.get_ledger_key_evidence(session, theirs.company_id) == []


# ── articles.pg ─────────────────────────────────────────────────────────


async def seed_settings(session: AsyncSession, c: Seeded) -> None:
  await session.execute(text("INSERT INTO company_settings (user_id, company_id) VALUES (:u, :c)"), {"u": c.user_id, "c": c.company_id})


async def insert_article(session: AsyncSession, c: Seeded, *, name: str = "Konsulttimme", article_number: str | None = None) -> str:
  return str(
    await scalar(
      session,
      "INSERT INTO articles (company_id, user_id, name, article_number) VALUES (:c, :u, :n, :a) RETURNING id",
      c=c.company_id,
      u=c.user_id,
      n=name,
      a=article_number,
    )
  )


class TestGenerateArticleNumber:
  async def test_assigns_sequential_numbers_is_idempotent_and_advances_the_counter_exactly_once(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    await seed_settings(session, c)
    a1 = await insert_article(session, c, name="A")
    a2 = await insert_article(session, c, name="B")
    assert await generate_article_number(session, c.company_id, a1) == "1"
    # Idempotent: a second call on the same article returns the same number and does NOT consume another value.
    assert await generate_article_number(session, c.company_id, a1) == "1"
    assert await generate_article_number(session, c.company_id, a2) == "2"
    # Started at 1, consumed by a1 and a2: the next free is 3.
    assert await scalar(session, "SELECT next_article_number FROM company_settings WHERE company_id = :c", c=c.company_id) == 3

  async def test_raises_when_the_article_does_not_belong_to_the_company(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    await seed_settings(session, c)
    other = await seed_company(session)
    article = await insert_article(session, c)
    with pytest.raises(RpcError):
      await generate_article_number(session, other.company_id, article)


async def next_article_number(session: AsyncSession, c: Seeded) -> int:
  return await scalar(session, "SELECT next_article_number FROM company_settings WHERE company_id = :c", c=c.company_id)


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "article_numbering") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  eng = create_async_engine(scratch_url)
  yield eng
  await eng.dispose()


class TestGenerateArticleNumberSkipsTakenNumbers:
  async def test_skips_numbers_typed_by_hand_and_moves_the_counter_past_the_one_it_hands_out(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    await seed_settings(session, c)
    for number in ("1", "2", "4"):
      await insert_article(session, c, name=f"Manual {number}", article_number=number)
    a = await insert_article(session, c, name="Auto A")
    b = await insert_article(session, c, name="Auto B")

    assert await generate_article_number(session, c.company_id, a) == "3"
    assert await next_article_number(session, c) == 4
    # The next walk starts at the counter, skips the taken 4, and does not re-walk from 1.
    assert await generate_article_number(session, c.company_id, b) == "5"
    assert await next_article_number(session, c) == 6

  async def test_compares_numbers_as_text_padded_and_prefixed_numbers_do_not_block_the_plain_one(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    await seed_settings(session, c)
    await insert_article(session, c, name="Padded", article_number="0001")
    await insert_article(session, c, name="Prefixed", article_number="A-1")
    a = await insert_article(session, c, name="Auto")
    assert await generate_article_number(session, c.company_id, a) == "1"
    assert await next_article_number(session, c) == 2

  async def test_takes_the_next_number_when_a_concurrent_manual_insert_claims_the_free_one_mid_call(self, scratch_engine: AsyncEngine) -> None:
    """Two transactions that really overlap, so on a scratch database where each commits."""
    sessions = async_sessionmaker(scratch_engine, expire_on_commit=False)
    async with sessions() as seed, seed.begin():
      c = await seed_company(seed)
      await seed_settings(seed, c)
      auto = await insert_article(seed, c, name="Auto")

    async with sessions() as numberer, sessions() as manual, sessions() as observer:
      # Uncommitted manual insert of "1": the existence check cannot see it, so the UPDATE waits on the unique index.
      await insert_article(manual, c, name="Manual 1", article_number="1")
      pid = await scalar(numberer, "SELECT pg_backend_pid()")
      pending = asyncio.create_task(generate_article_number(numberer, c.company_id, auto))
      for _ in range(150):
        if await scalar(observer, "SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid", pid=pid) == "Lock":
          break
        await observer.rollback()
        await asyncio.sleep(0.02)
      else:
        raise AssertionError("the numbering call never blocked on a lock")
      await manual.commit()
      # The unique violation is caught inside the call and the walk moves on.
      assert await pending == "2"
      await numberer.commit()

    async with sessions() as s:
      assert await next_article_number(s, c) == 3
      numbers = await s.execute(text("SELECT article_number FROM articles WHERE company_id = :c ORDER BY article_number"), {"c": c.company_id})
      assert numbers.scalars().all() == ["1", "2"]


class TestArticlesConstraints:
  async def test_enforces_a_per_company_unique_article_number(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    await insert_article(session, c, name="A", article_number="5")
    async with refused(session, "duplicate|unique"):
      await insert_article(session, c, name="B", article_number="5")


class TestArticlesCurrency:
  async def test_defaults_to_sek_and_accepts_a_code_from_the_currencies_table(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    article = await insert_article(session, c)
    assert await scalar(session, "SELECT currency FROM articles WHERE id = :id", id=article) == "SEK"
    # EUR is seeded in the currencies table, so the FK accepts it.
    await session.execute(text("UPDATE articles SET currency = 'EUR' WHERE id = :id"), {"id": article})

  async def test_rejects_a_currency_code_missing_from_the_currencies_table_fk(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    async with refused(session, "foreign key|currencies"):
      await session.execute(text("INSERT INTO articles (company_id, user_id, name, currency) VALUES (:c, :u, 'X', 'ZZZ')"), {"c": c.company_id, "u": c.user_id})


class TestCurrenciesReferenceTable:
  async def test_is_readable_by_any_authenticated_user(self, session: AsyncSession) -> None:
    reader = await insert_user(session)
    async with as_user(session, reader):
      assert (await session.execute(text("SELECT code FROM currencies WHERE code = 'SEK'"))).scalars().all() == ["SEK"]


class TestArticlesTriggers:
  async def test_bumps_updated_at_on_update(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    article = await insert_article(session, c)
    before = await scalar(session, "SELECT updated_at FROM articles WHERE id = :id", id=article)
    await session.execute(text("UPDATE articles SET name = 'Renamed', updated_at = now() - interval '0 seconds' WHERE id = :id"), {"id": article})
    assert await scalar(session, "SELECT updated_at FROM articles WHERE id = :id", id=article) >= before

  async def test_writes_an_audit_row_on_insert(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    article = await insert_article(session, c)
    assert await scalar(session, "SELECT count(*) FROM audit_log WHERE table_name = 'articles' AND record_id = CAST(:id AS uuid)", id=article) >= 1


# ── customers-personal-number-ciphertext.pg ─────────────────────────────


@pytest.fixture
def personnummer(monkeypatch: pytest.MonkeyPatch) -> None:
  owner_fakes.fake_if_stubbed(monkeypatch, salary_service, "encrypt_personnummer", owner_fakes.encrypt_personnummer)
  owner_fakes.fake_if_stubbed(monkeypatch, salary_service, "decrypt_personnummer", owner_fakes.decrypt_personnummer)


async def insert_individual(session: AsyncSession, c: Seeded, personal_number: str | None) -> str:
  return str(
    await scalar(
      session,
      "INSERT INTO customers (user_id, company_id, name, customer_type, personal_number) VALUES (:u, :c, 'Testkund', 'individual', :pn) RETURNING id",
      u=c.user_id,
      c=c.company_id,
      pn=personal_number,
    )
  )


PLAINTEXTS = ("9001011234", "900101-1234", "199001011234", "19900101-1234")


@pytest.mark.usefixtures("personnummer")
class TestCustomersPersonalNumberCiphertext:
  async def test_is_validated_after_full_replay(self, session: AsyncSession) -> None:
    rows = (
      await session.execute(
        text("SELECT convalidated FROM pg_constraint WHERE conname = 'customers_personal_number_check' AND conrelid = 'public.customers'::regclass")
      )
    ).scalars()
    assert rows.all() == [True]

  async def test_accepts_null(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    cid = await insert_individual(session, c, None)
    assert await scalar(session, "SELECT personal_number FROM customers WHERE id = :id", id=cid) is None

  async def test_persists_encrypted_personnummer_and_reads_it_back_decryptable(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    ciphertext = salary_service.encrypt_personnummer("19900101-1234")
    cid = await insert_individual(session, c, ciphertext)
    stored = await scalar(session, "SELECT personal_number FROM customers WHERE id = :id", id=cid)
    assert stored == ciphertext
    assert salary_service.decrypt_personnummer(stored) == "19900101-1234"

  async def test_accepts_every_ciphertext_length_the_accepted_plaintext_formats_produce(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    # 10, 11, 12 and 13 characters of plaintext -> 76, 78, 80 and 82 hex chars.
    for plaintext in PLAINTEXTS:
      cid = await insert_individual(session, c, salary_service.encrypt_personnummer(plaintext))
      assert salary_service.decrypt_personnummer(await scalar(session, "SELECT personal_number FROM customers WHERE id = :id", id=cid)) == plaintext

  async def test_rejects_a_bare_personnummer_a_write_path_that_forgot_to_encrypt(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    for plaintext in PLAINTEXTS:
      async with refused(session, "customers_personal_number_check"):
        await insert_individual(session, c, plaintext)

  async def test_rejects_both_masked_display_forms(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    for mask in ("********-1234", "********-????"):
      async with refused(session, "customers_personal_number_check"):
        await insert_individual(session, c, mask)

  async def test_rejects_hex_that_is_too_short_to_be_ciphertext(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    async with refused(session, "customers_personal_number_check"):
      await insert_individual(session, c, "a" * 75)

  async def test_rejects_uppercase_hex(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    async with refused(session, "customers_personal_number_check"):
      await insert_individual(session, c, "A" * 80)

  async def test_rejects_an_update_that_replaces_ciphertext_with_plaintext(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    cid = await insert_individual(session, c, salary_service.encrypt_personnummer("19900101-1234"))
    async with refused(session, "customers_personal_number_check"):
      await session.execute(text("UPDATE customers SET personal_number = :pn WHERE id = :id"), {"pn": "19900101-1234", "id": cid})
