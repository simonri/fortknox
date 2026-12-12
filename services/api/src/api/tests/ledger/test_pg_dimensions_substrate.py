"""Port of tests/pg/dimensions-substrate.pg.test.ts (20260702084500, dimensions PR1, and the guards of 20260928200100 /
20260928200200): the registry tables and their tenant scope, ensure_company_dimensions, the registry guard triggers,
journal_entry_lines.dimensions with its CHECKs, and the load-bearing property: the dimensions map on a POSTED line is
frozen by the existing line-immutability trigger.

Translated:
- ensure_company_dimensions is the Python service api.dimensions.ensure (db_objects: ledger, python_service); a
  signed-in caller (withUserContext) is `as_user`. The TS proved a call wrote nothing with txid_current_if_assigned()
  staying NULL in a transaction of its own; a test here shares the session's transaction with its seed, so the proof
  is that the call inserted, updated and deleted no dimensions row (pg_stat_xact_user_tables, read before and after).
- Accounted's RLS cases run inside tenancy's company_scope (PLAN 4.2): ORM statements see only the member's company,
  and an ORM write of another company's row is refused before the database (CrossTenantWriteError).
- `commitEntry` called commit_journal_entry only to get a posted line; that RPC is bookkeeping's engine commit (a
  PortStub on this branch), so a draft is posted the way the pg fixtures post one: a voucher number, then
  draft -> posted with every trigger on, and the deferred balance check fired (docs/port/DECISIONS.md).
"""

import json
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import CrossTenantWriteError, company_scope
from api.dimensions.ensure import EnsureDimensionsError, ensure_company_dimensions
from api.models.ledger import Dimension, DimensionValue
from api.tests.fixtures.pg import Seeded, as_user, commit_checks, insert_company_member, insert_draft_journal_entry, insert_user, refused, scalar, seed_company
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def seed_with_dimensions(session: AsyncSession) -> Seeded:
  seeded = await seed_company(session)
  await ensure_company_dimensions(session, seeded.company_id)
  return seeded


async def dimension_id(session: AsyncSession, company_id: UUID, sie_dim_no: int) -> UUID:
  return await scalar(session, "SELECT id FROM dimensions WHERE company_id = :c AND sie_dim_no = :n", c=company_id, n=sie_dim_no)


async def insert_value(session: AsyncSession, company_id: UUID, dim_id: UUID, code: str, name: str | None = None) -> UUID:
  value_id = uuid4()
  await session.execute(
    text("INSERT INTO dimension_values (id, company_id, dimension_id, code, name) VALUES (:id, :c, :d, :code, :name)"),
    {"id": value_id, "c": company_id, "d": dim_id, "code": code, "name": name or code},
  )
  return value_id


async def insert_dimensioned_lines(session: AsyncSession, entry_id: UUID, dimensions: dict[str, str], amount: int = 1000) -> UUID:
  """A balanced line pair where the debit line carries the dimensions map."""
  line_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO journal_entry_lines (id, journal_entry_id, account_number, debit_amount, credit_amount, dimensions)
      VALUES (:id, :e, '4010', :amount, 0, CAST(:dims AS jsonb)),
             (gen_random_uuid(), :e, '1930', 0, :amount, '{}')
    """),
    {"id": line_id, "e": entry_id, "amount": amount, "dims": json.dumps(dimensions)},
  )
  return line_id


async def dimensions_writes(session: AsyncSession) -> int:
  """Rows of dimensions this transaction has inserted, updated or deleted so far."""
  return await scalar(
    session,
    "SELECT n_tup_ins + n_tup_upd + n_tup_del FROM pg_stat_xact_user_tables WHERE schemaname = 'public' AND relname = 'dimensions'",
  )


async def commit_entry(session: AsyncSession, company_id: UUID, entry_id: UUID) -> None:
  """Post the draft with the company's next A number (what commit_journal_entry left behind for these cases)."""
  await session.execute(
    text("""
      UPDATE journal_entries
         SET status = 'posted',
             voucher_number = (SELECT coalesce(max(voucher_number), 0) + 1 FROM journal_entries WHERE company_id = :c AND voucher_series = 'A')
       WHERE id = :id AND company_id = :c
    """),
    {"c": company_id, "id": entry_id},
  )
  await commit_checks(session)


class TestEnsureCompanyDimensions:
  async def test_creates_system_dims_1_and_6_idempotently(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await ensure_company_dimensions(session, seeded.company_id)
    await ensure_company_dimensions(session, seeded.company_id)

    rows = (
      await session.execute(
        text("SELECT sie_dim_no, name, resets_annually, is_system FROM dimensions WHERE company_id = :c ORDER BY sie_dim_no"),
        {"c": seeded.company_id},
      )
    ).all()
    assert [tuple(r) for r in rows] == [(1, "Kostnadsställe", True, True), (6, "Projekt", False, True)]

  async def test_rejects_a_signed_in_caller_who_is_not_a_member_of_the_company(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    outsider = await seed_company(session)

    async with as_user(session, outsider.user_id):
      with pytest.raises(EnsureDimensionsError, match="not a member"):
        await ensure_company_dimensions(session, seeded.company_id)

  async def test_allows_a_member_to_call_it_in_their_user_context(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    async with as_user(session, seeded.user_id):
      await ensure_company_dimensions(session, seeded.company_id)
      rows = (await session.execute(text("SELECT sie_dim_no FROM dimensions WHERE company_id = :c ORDER BY sie_dim_no"), {"c": seeded.company_id})).all()
    assert [r[0] for r in rows] == [1, 6]

  # 20261026209000: the registry read (GET /api/dimensions) calls the seed first. A viewer used to get 42501 there even
  # when both rows existed, because the writer-role BEFORE INSERT trigger runs before ON CONFLICT.
  async def test_lets_a_viewer_and_the_owner_read_a_seeded_registry_without_writing(self, session: AsyncSession) -> None:
    seeded = await seed_with_dimensions(session)
    viewer = await insert_user(session)
    await insert_company_member(session, seeded.company_id, viewer, "viewer")

    for caller in (viewer, seeded.user_id):
      async with as_user(session, caller):
        before = await dimensions_writes(session)
        await ensure_company_dimensions(session, seeded.company_id)
        assert await dimensions_writes(session) == before
        rows = (await session.execute(text("SELECT sie_dim_no FROM dimensions WHERE company_id = :c ORDER BY sie_dim_no"), {"c": seeded.company_id})).all()
        assert [r[0] for r in rows] == [1, 6]

  async def test_lets_a_viewer_call_it_on_an_unseeded_company_no_error_nothing_seeded(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    viewer = await insert_user(session)
    await insert_company_member(session, seeded.company_id, viewer, "viewer")

    async with as_user(session, viewer):
      before = await dimensions_writes(session)
      await ensure_company_dimensions(session, seeded.company_id)
      assert await dimensions_writes(session) == before
      assert await scalar(session, "SELECT count(*)::int FROM dimensions WHERE company_id = :c", c=seeded.company_id) == 0

      # The viewer's own writes stay refused, at the write itself.
      async with refused(session) as refusal:
        await session.execute(
          text("""
            INSERT INTO dimensions (company_id, sie_dim_no, name, resets_annually, is_system, sort_order)
            VALUES (:c, 20, 'Region', false, false, 30)
          """),
          {"c": seeded.company_id},
        )
      assert refusal.sqlstate == "42501"

  async def test_seeds_only_the_missing_system_dimension_for_a_writer_and_keeps_the_existing_row(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await session.execute(
      text("""
        INSERT INTO dimensions (company_id, sie_dim_no, name, resets_annually, is_system, sort_order)
        VALUES (:c, 1, 'Kostnadsställe', true, true, 10)
      """),
      {"c": seeded.company_id},
    )
    existing = await dimension_id(session, seeded.company_id, 1)
    member = await insert_user(session)
    await insert_company_member(session, seeded.company_id, member, "member")

    async with as_user(session, member):
      await ensure_company_dimensions(session, seeded.company_id)
      rows = (
        await session.execute(
          text("SELECT id, sie_dim_no, name, is_system FROM dimensions WHERE company_id = :c ORDER BY sie_dim_no"),
          {"c": seeded.company_id},
        )
      ).all()
    assert [(r.sie_dim_no, r.name, r.is_system) for r in rows] == [(1, "Kostnadsställe", True), (6, "Projekt", True)]
    assert rows[0].id == existing


class TestRegistryTenantScope:
  async def test_hides_other_companies_dimensions_and_blocks_cross_company_inserts(self, session: AsyncSession) -> None:
    a = await seed_with_dimensions(session)
    b = await seed_with_dimensions(session)
    b_dim_id = await dimension_id(session, b.company_id, 6)

    async with company_scope(session, a.user_id, a.company_id):
      rows = (await session.execute(select(Dimension.company_id))).all()
      assert rows
      assert all(r[0] == a.company_id for r in rows)

      foreign = DimensionValue(company_id=b.company_id, dimension_id=b_dim_id, code="X", name="X")
      session.add(foreign)
      with pytest.raises(CrossTenantWriteError):
        await session.flush()
      session.expunge(foreign)

  async def test_lets_a_member_manage_values_in_their_own_company_including_delete(self, session: AsyncSession) -> None:
    seeded = await seed_with_dimensions(session)
    dim_id = await dimension_id(session, seeded.company_id, 6)

    async with company_scope(session, seeded.user_id, seeded.company_id):
      session.add(DimensionValue(company_id=seeded.company_id, dimension_id=dim_id, code="P001", name="Projekt Alpha"))
      await session.flush()
      await session.execute(
        update(DimensionValue).where(DimensionValue.company_id == seeded.company_id, DimensionValue.code == "P001").values(is_active=False),
        execution_options={"synchronize_session": False},
      )
      deleted = await session.execute(
        delete(DimensionValue).where(DimensionValue.company_id == seeded.company_id, DimensionValue.code == "P001"),
        execution_options={"synchronize_session": False},
      )
      assert deleted.rowcount == 1  # type: ignore[attr-defined]
      session.expunge_all()


class TestRegistryGuardTriggers:
  async def test_blocks_deleting_a_system_dimension(self, session: AsyncSession) -> None:
    seeded = await seed_with_dimensions(session)
    async with refused(session, "kan inte tas bort"):
      await session.execute(text("DELETE FROM dimensions WHERE company_id = :c AND sie_dim_no = 6"), {"c": seeded.company_id})

  async def test_blocks_renumbering_a_dimension(self, session: AsyncSession) -> None:
    seeded = await seed_with_dimensions(session)
    async with refused(session, "kan inte ändras"):
      await session.execute(text("UPDATE dimensions SET sie_dim_no = 7 WHERE company_id = :c AND sie_dim_no = 6"), {"c": seeded.company_id})

  async def test_code_check_forbids_sie_framing_breaking_characters(self, session: AsyncSession) -> None:
    seeded = await seed_with_dimensions(session)
    dim_id = await dimension_id(session, seeded.company_id, 6)
    async with refused(session, "(?i)check"):
      await insert_value(session, seeded.company_id, dim_id, 'P"1')


# 20260928200100: tagged lines reference a value by its (sie_dim_no, code) text, so a value's code, dimension and
# company are immutable.
class TestDimensionValuesIdentityGuard:
  async def test_blocks_changing_a_value_code_dimension_or_company_while_other_columns_stay_editable(self, session: AsyncSession) -> None:
    a = await seed_with_dimensions(session)
    b = await seed_with_dimensions(session)
    a_dim6 = await dimension_id(session, a.company_id, 6)
    a_dim1 = await dimension_id(session, a.company_id, 1)
    b_dim6 = await dimension_id(session, b.company_id, 6)
    value_id = await insert_value(session, a.company_id, a_dim6, "P001")

    async with refused(session) as renamed:
      await session.execute(text("UPDATE dimension_values SET code = 'P999' WHERE id = :id"), {"id": value_id})
    assert renamed.sqlstate == "P0001"
    assert "kan inte ändras" in renamed.message

    async with refused(session, "kan inte flyttas"):
      await session.execute(text("UPDATE dimension_values SET dimension_id = :d WHERE id = :id"), {"id": value_id, "d": a_dim1})
    async with refused(session, "kan inte flyttas"):
      await session.execute(
        text("UPDATE dimension_values SET company_id = :c, dimension_id = :d WHERE id = :id"), {"id": value_id, "c": b.company_id, "d": b_dim6}
      )

    # What the value routes do write stays writable, and naming an identity column without changing it is a no-op.
    await session.execute(
      text("""
        UPDATE dimension_values
           SET name = 'Projekt Alfa', is_active = false, start_date = '2026-01-01',
               end_date = '2026-12-31', attributes = '{"ansvarig":"Eva"}', code = code
         WHERE id = :id
      """),
      {"id": value_id},
    )
    row = (
      (await session.execute(text("SELECT code, name, is_active, company_id, dimension_id FROM dimension_values WHERE id = :id"), {"id": value_id}))
      .mappings()
      .one()
    )
    assert dict(row) == {"code": "P001", "name": "Projekt Alfa", "is_active": False, "company_id": a.company_id, "dimension_id": a_dim6}

  async def test_refuses_the_rename_from_a_writer_session_so_a_tagged_value_never_slips_past_the_retention_guard(self, session: AsyncSession) -> None:
    seeded = await seed_with_dimensions(session)
    dim_id = await dimension_id(session, seeded.company_id, 6)
    await insert_value(session, seeded.company_id, dim_id, "P001")
    entry_id = await insert_draft_journal_entry(session, seeded)
    await insert_dimensioned_lines(session, entry_id, {"6": "P001"})
    await commit_entry(session, seeded.company_id, entry_id)

    # The shape of the old hole: a writer renames the code, which would orphan the posted tag and leave the renamed
    # row deletable.
    async with as_user(session, seeded.user_id, seeded.company_id):
      async with refused(session, "kan inte ändras"):
        await session.execute(text("UPDATE dimension_values SET code = 'P002' WHERE company_id = :c AND code = 'P001'"), {"c": seeded.company_id})

    async with refused(session, "arkivera"):
      await session.execute(text("DELETE FROM dimension_values WHERE company_id = :c AND code = 'P001'"), {"c": seeded.company_id})

  async def test_lets_the_parent_value_id_on_delete_set_null_cascade_through(self, session: AsyncSession) -> None:
    seeded = await seed_with_dimensions(session)
    dim_id = await dimension_id(session, seeded.company_id, 6)
    parent_id = await insert_value(session, seeded.company_id, dim_id, "P100")
    child_id = await insert_value(session, seeded.company_id, dim_id, "P101")
    await session.execute(text("UPDATE dimension_values SET parent_value_id = :p WHERE id = :id"), {"id": child_id, "p": parent_id})

    await session.execute(text("DELETE FROM dimension_values WHERE id = :id"), {"id": parent_id})

    rows = (await session.execute(text("SELECT code, parent_value_id FROM dimension_values WHERE id = :id"), {"id": child_id})).all()
    assert [tuple(r) for r in rows] == [("P101", None)]


class TestDimensionValuesRetention:
  async def test_blocks_deleting_a_value_referenced_by_a_posted_line_and_allows_an_unreferenced_one(self, session: AsyncSession) -> None:
    seeded = await seed_with_dimensions(session)
    dim_id = await dimension_id(session, seeded.company_id, 6)
    await insert_value(session, seeded.company_id, dim_id, "P001")
    await insert_value(session, seeded.company_id, dim_id, "P002")

    entry_id = await insert_draft_journal_entry(session, seeded)
    await insert_dimensioned_lines(session, entry_id, {"6": "P001"})
    await commit_entry(session, seeded.company_id, entry_id)

    async with refused(session, "arkivera"):
      await session.execute(text("DELETE FROM dimension_values WHERE company_id = :c AND code = 'P001'"), {"c": seeded.company_id})

    deleted = await session.execute(text("DELETE FROM dimension_values WHERE company_id = :c AND code = 'P002'"), {"c": seeded.company_id})
    assert deleted.rowcount == 1  # type: ignore[attr-defined]

  async def test_blocks_deleting_a_non_system_dimension_whose_number_is_on_posted_lines(self, session: AsyncSession) -> None:
    seeded = await seed_with_dimensions(session)
    # Custom dim 20 with a tagged, posted line (the cascade path).
    await session.execute(text("INSERT INTO dimensions (company_id, sie_dim_no, name) VALUES (:c, 20, 'Avdelning')"), {"c": seeded.company_id})
    entry_id = await insert_draft_journal_entry(session, seeded)
    await insert_dimensioned_lines(session, entry_id, {"20": "SYD"})
    await commit_entry(session, seeded.company_id, entry_id)

    async with refused(session, "kan inte tas bort"):
      await session.execute(text("DELETE FROM dimensions WHERE company_id = :c AND sie_dim_no = 20"), {"c": seeded.company_id})


MALFORMED_BAGS = [
  '{"1":null}',  # JSON null
  '{"x":"KS01"}',  # not a dimension number
  '{"01":"KS01"}',  # non-canonical number
  '{"0":"KS01"}',  # there is no dimension 0
  '{"1":5}',  # a number, not a code
  '{"1":{"a":"b"}}',  # nested object
  '{"1":["KS01"]}',  # array
  '{"1":""}',  # empty code
  r'{"1":"K\"S"}',  # characters that break SIE field framing
  '{"1":"K{S"}',
  '{"1":"K}S"}',
  json.dumps({"1": "K" * 41}),  # longer than a registry code
  '{"1":"KS01","6":7}',  # one bad pair spoils the bag
]

WELL_FORMED_BAGS: list[dict[str, str]] = [
  {},
  {"1": "KS01"},
  {"1": "KS01", "6": "P001", "20": "SYD"},
  {"6": "Å" * 40},  # 40 characters, 80 bytes: counted in characters
  {"6": "P 001 (gammal)"},
]


class TestJournalEntryLinesDimensions:
  async def test_rejects_non_object_values_via_check(self, session: AsyncSession) -> None:
    entry_id = await insert_draft_journal_entry(session, await seed_company(session))
    async with refused(session, "jel_dimensions_is_object"):
      await session.execute(
        text("""
          INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, dimensions)
          VALUES (:e, '1930', 100, 0, '["not","a","map"]')
        """),
        {"e": entry_id},
      )

  # 20260928200200: the bag contract of DimensionsBagSchema and the dimension_values.code CHECK, enforced for every
  # writer.
  async def test_rejects_malformed_bags_on_insert_and_update_via_jel_dimensions_well_formed(self, session: AsyncSession) -> None:
    entry_id = await insert_draft_journal_entry(session, await seed_company(session))
    for bag in MALFORMED_BAGS:
      async with refused(session, "jel_dimensions_well_formed"):
        await session.execute(
          text("""
            INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, dimensions)
            VALUES (:e, '1930', 100, 0, CAST(:bag AS jsonb))
          """),
          {"e": entry_id, "bag": bag},
        )

    # A NOT VALID constraint still guards every new row version.
    line_id = await insert_dimensioned_lines(session, entry_id, {"6": "P001"})
    async with refused(session, "jel_dimensions_well_formed"):
      await session.execute(text("UPDATE journal_entry_lines SET dimensions = CAST(:bag AS jsonb) WHERE id = :id"), {"id": line_id, "bag": '{"6":5}'})

  async def test_accepts_an_empty_bag_and_every_bag_the_registry_code_check_accepts(self, session: AsyncSession) -> None:
    entry_id = await insert_draft_journal_entry(session, await seed_company(session))
    for bag in WELL_FORMED_BAGS:
      line_id = await insert_dimensioned_lines(session, entry_id, bag)
      assert await scalar(session, "SELECT dimensions FROM journal_entry_lines WHERE id = :id", id=line_id) == bag

  async def test_defaults_to_an_empty_bag_so_dimension_less_writers_stay_valid(self, session: AsyncSession) -> None:
    entry_id = await insert_draft_journal_entry(session, await seed_company(session))
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount)
        VALUES (:e, '1930', 100, 0), (:e, '3001', 0, 100)
      """),
      {"e": entry_id},
    )
    rows = (await session.execute(text("SELECT dimensions FROM journal_entry_lines WHERE journal_entry_id = :e"), {"e": entry_id})).all()
    assert [r[0] for r in rows] == [{}, {}]

  async def test_is_mutable_on_drafts_but_frozen_on_posted_lines(self, session: AsyncSession) -> None:
    seeded = await seed_with_dimensions(session)
    dim_id = await dimension_id(session, seeded.company_id, 6)
    await insert_value(session, seeded.company_id, dim_id, "P001")

    entry_id = await insert_draft_journal_entry(session, seeded)
    line_id = await insert_dimensioned_lines(session, entry_id, {"6": "P001"})

    # Draft: retagging is allowed (PR9: the bag alone, the mirrors generate).
    await session.execute(text("""UPDATE journal_entry_lines SET dimensions = '{"6":"P002"}' WHERE id = :id"""), {"id": line_id})

    await commit_entry(session, seeded.company_id, entry_id)

    # Posted: ANY update of the dimensions map is blocked by the existing trigger.
    async with refused(session, "Cannot UPDATE lines of a posted journal entry"):
      await session.execute(text("""UPDATE journal_entry_lines SET dimensions = '{"6":"P999"}' WHERE id = :id"""), {"id": line_id})

    # And the committed map survived intact.
    row = (await session.execute(text("SELECT dimensions, cost_center, project FROM journal_entry_lines WHERE id = :id"), {"id": line_id})).one()
    assert row.dimensions == {"6": "P002"}
    assert row.project == "P002"
    assert row.cost_center is None


class TestCompanySettingsDimensionsEnabled:
  # 20260928200200: the old comment claimed the flag is never load-bearing; validateEntryDimensions skips registry
  # validation while it is off.
  async def test_documents_that_the_flag_gates_registry_validation(self, session: AsyncSession) -> None:
    comment = await scalar(
      session,
      """
      SELECT col_description('public.company_settings'::regclass, a.attnum)
        FROM pg_attribute a
       WHERE a.attrelid = 'public.company_settings'::regclass AND a.attname = 'dimensions_enabled'
      """,
    )
    assert "validateEntryDimensions" in comment
    assert "never load-bearing" not in comment.lower()
