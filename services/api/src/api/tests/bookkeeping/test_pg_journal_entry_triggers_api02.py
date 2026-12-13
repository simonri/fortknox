"""Ports of four bookkeeping test files of bookkeeping.api.02 that pin database behavior and the commit attribution:

- src/lib/bookkeeping/__tests__/journal-entry-notes-immutability.pg.test.ts (6): the notes-only carve-out of
  enforce_journal_entry_immutability.
- src/lib/bookkeeping/__tests__/commit-actor.pg.test.ts (7; 6 here): commit_journal_entry's actor attribution
  (committed_actor_* and the COMMIT audit row). The seventh case ("exactly one commit_journal_entry signature, no
  PostgREST overload ambiguity") is dropped: the RPC is a Python service in Fortknox (db_objects python_service), so
  there is no SQL overload for PostgREST to resolve.
- src/lib/bookkeeping/__tests__/voucher-series-defaults.pg.test.ts (3): company_settings'
  default_voucher_series_per_source_type.
- src/lib/bookkeeping/__tests__/actor-context.test.ts (4): run_with_actor / get_actor.
"""

import asyncio
import json
from uuid import UUID

import pytest
from api.bookkeeping import journal_rpc
from api.bookkeeping.actor_context import CommitActor, get_actor, run_with_actor
from api.bookkeeping.voucher_series_resolver import STANDARD_VOUCHER_SERIES_MAP
from api.tests.fixtures.pg import (
  Seeded,
  insert_balanced_lines,
  insert_company,
  insert_company_member,
  insert_draft_journal_entry,
  insert_posted_journal_entry,
  insert_user,
  refused,
  seed_company,
)
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def notes_of(session: AsyncSession, entry_id: UUID) -> tuple[str | None, str]:
  row = (await session.execute(text("SELECT notes, status FROM journal_entries WHERE id = :id"), {"id": entry_id})).one()
  return row[0], row[1]


# ── journal-entry-notes-immutability.pg ──────────────────────────────────────────────────────────────────────


class TestNotesImmutability:
  async def test_allows_setting_notes_on_a_posted_entry(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
    await session.execute(text("UPDATE journal_entries SET notes = 'Underlag saknas, frågar kunden' WHERE id = :id"), {"id": entry_id})
    assert await notes_of(session, entry_id) == ("Underlag saknas, frågar kunden", "posted")

  async def test_allows_clearing_notes_on_a_posted_entry(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await insert_draft_journal_entry(session, s, voucher_number=1)
    await session.execute(text("UPDATE journal_entries SET notes = 'existing note' WHERE id = :id"), {"id": entry_id})
    await insert_balanced_lines(session, entry_id)
    await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})
    await session.execute(text("UPDATE journal_entries SET notes = NULL WHERE id = :id"), {"id": entry_id})
    assert (await notes_of(session, entry_id))[0] is None

  async def test_allows_notes_edits_on_a_reversed_entry(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
    await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": entry_id})
    await session.execute(text("UPDATE journal_entries SET notes = 'Makulerad pga dubbelbokning' WHERE id = :id"), {"id": entry_id})
    assert await notes_of(session, entry_id) == ("Makulerad pga dubbelbokning", "reversed")

  async def test_still_blocks_editing_a_bookkeeping_field_on_a_posted_entry(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
    async with refused(session, "(?i)Cannot modify a posted journal entry"):
      await session.execute(text("UPDATE journal_entries SET description = 'tampered' WHERE id = :id"), {"id": entry_id})

  async def test_blocks_a_notes_edit_bundled_with_a_bookkeeping_field_change(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
    async with refused(session, "(?i)Cannot modify a posted journal entry"):
      await session.execute(text("UPDATE journal_entries SET notes = 'looks innocent', entry_date = DATE '2026-07-01' WHERE id = :id"), {"id": entry_id})
    row = (await session.execute(text("SELECT notes, entry_date::text FROM journal_entries WHERE id = :id"), {"id": entry_id})).one()
    assert (row[0], row[1]) == (None, "2026-06-01")

  async def test_still_blocks_notes_edits_when_the_fiscal_period_is_locked(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": s.fiscal_period_id})
    async with refused(session, "(?i)locked/closed fiscal period"):
      await session.execute(text("UPDATE journal_entries SET notes = 'too late' WHERE id = :id"), {"id": entry_id})


# ── commit-actor.pg ──────────────────────────────────────────────────────────────────────────────────────────


async def seed_draft(session: AsyncSession) -> tuple[Seeded, UUID]:
  s = await seed_company(session)
  entry_id = await insert_draft_journal_entry(session, s)
  await insert_balanced_lines(session, entry_id)
  return s, entry_id


async def commit_audit(session: AsyncSession, entry_id: UUID) -> list[tuple[str, str | None]]:
  rows = await session.execute(text("SELECT actor_type, actor_label FROM audit_log WHERE record_id = :id AND action = 'COMMIT'"), {"id": entry_id})
  return [(r[0], r[1]) for r in rows]


async def committed_actor(session: AsyncSession, entry_id: UUID) -> tuple[str | None, str | None]:
  row = (await session.execute(text("SELECT committed_actor_type, committed_actor_label FROM journal_entries WHERE id = :id"), {"id": entry_id})).one()
  return row[0], row[1]


class TestCommitActor:
  async def test_stamps_committed_actor_and_the_commit_audit_row_when_an_actor_is_in_scope(self, session: AsyncSession) -> None:
    s, entry_id = await seed_draft(session)
    await run_with_actor(CommitActor("api_key", "Claude Desktop"), lambda: journal_rpc.commit_journal_entry(session, s.company_id, entry_id, "api_key"))
    row = (
      await session.execute(
        text("SELECT status, commit_method, committed_actor_type, committed_actor_label FROM journal_entries WHERE id = :id"), {"id": entry_id}
      )
    ).one()
    assert tuple(row) == ("posted", "api_key", "api_key", "Claude Desktop")
    assert await commit_audit(session, entry_id) == [("api_key", "Claude Desktop")]

  async def test_keeps_the_pre_attribution_behaviour_outside_an_actor_scope(self, session: AsyncSession) -> None:
    s, entry_id = await seed_draft(session)
    await journal_rpc.commit_journal_entry(session, s.company_id, entry_id)
    assert await committed_actor(session, entry_id) == (None, None)
    # The audit row falls back to 'user'.
    assert await commit_audit(session, entry_id) == [("user", None)]

  async def test_rejects_committed_actor_type_values_outside_the_check_list(self, session: AsyncSession) -> None:
    s, entry_id = await seed_draft(session)
    with pytest.raises(journal_rpc.RpcError) as raised:
      await run_with_actor(CommitActor("robot", None), lambda: journal_rpc.commit_journal_entry(session, s.company_id, entry_id))  # type: ignore[arg-type]
    assert raised.value.code == "23514"

  async def test_does_not_leak_the_actor_into_later_commits(self, session: AsyncSession) -> None:
    a, a_entry = await seed_draft(session)
    b, b_entry = await seed_draft(session)
    await run_with_actor(CommitActor("api_key", "Leaky Key"), lambda: journal_rpc.commit_journal_entry(session, a.company_id, a_entry))
    await journal_rpc.commit_journal_entry(session, b.company_id, b_entry)
    assert await commit_audit(session, a_entry) == [("api_key", "Leaky Key")]
    assert await commit_audit(session, b_entry) == [("user", None)]
    assert await committed_actor(session, b_entry) == (None, None)

  async def test_freezes_committed_actor_after_posting(self, session: AsyncSession) -> None:
    s, entry_id = await seed_draft(session)
    await run_with_actor(CommitActor("api_key", "Original"), lambda: journal_rpc.commit_journal_entry(session, s.company_id, entry_id))
    async with refused(session, "(?i)Cannot modify a posted journal entry"):
      await session.execute(text("UPDATE journal_entries SET committed_actor_label = 'tampered' WHERE id = :id"), {"id": entry_id})

  async def test_stamps_a_storno_and_its_rattelse_with_the_correcting_actor_and_leaves_the_original_alone(self, session: AsyncSession) -> None:
    # The storno paths insert their storno and rättelse as unnumbered drafts and post them through this RPC; the new
    # verifikat carry the correcting actor, the original keeps its own stamp and is never re-stamped.
    s, original_id = await seed_draft(session)
    await journal_rpc.commit_journal_entry(session, s.company_id, original_id)

    async def draft(source_type: str, link: UUID) -> UUID:
      return (
        await session.execute(
          text("""
            INSERT INTO journal_entries
              (user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date,
               description, source_type, status, reverses_id, correction_of_id)
            VALUES (:u, :c, :fp, 0, 'A', '2026-06-15', :st, :st, 'draft', :rev, :corr)
            RETURNING id
          """),
          {
            "u": s.user_id,
            "c": s.company_id,
            "fp": s.fiscal_period_id,
            "st": source_type,
            "rev": link if source_type == "storno" else None,
            "corr": link if source_type == "correction" else None,
          },
        )
      ).scalar_one()

    async def commit_as(entry_id: UUID) -> int:
      result = await run_with_actor(
        CommitActor("mcp_oauth", "Claude (Anthropic)"), lambda: journal_rpc.commit_journal_entry(session, s.company_id, entry_id, "api_key")
      )
      return result["voucher_number"]

    storno_id = await draft("storno", original_id)
    await session.execute(
      text(
        "INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount)"
        + " VALUES (:id, '1930', 0, 1000), (:id, '3001', 1000, 0)"
      ),
      {"id": storno_id},
    )
    storno_number = await commit_as(storno_id)
    correction_id = await draft("correction", original_id)
    await insert_balanced_lines(session, correction_id, 1200)
    correction_number = await commit_as(correction_id)
    await session.execute(
      text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :storno WHERE id = :id AND status = 'posted'"),
      {"id": original_id, "storno": storno_id},
    )

    assert correction_number == storno_number + 1
    rows = await session.execute(
      text("SELECT id, status, commit_method, committed_actor_type, committed_actor_label FROM journal_entries WHERE id = ANY(:ids)"),
      {"ids": [original_id, storno_id, correction_id]},
    )
    by_id = {r[0]: tuple(r[1:]) for r in rows}
    assert by_id[original_id][0] == "reversed"
    assert by_id[original_id][1] is None
    assert by_id[original_id][2] is None
    for entry_id in (storno_id, correction_id):
      assert by_id[entry_id] == ("posted", "api_key", "mcp_oauth", "Claude (Anthropic)")
      assert await commit_audit(session, entry_id) == [("mcp_oauth", "Claude (Anthropic)")]


# ── voucher-series-defaults.pg ───────────────────────────────────────────────────────────────────────────────


async def settings_company(session: AsyncSession) -> UUID:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  await session.execute(
    text("INSERT INTO company_settings (user_id, company_id) VALUES (:u, :c) ON CONFLICT (company_id) DO NOTHING"), {"u": user_id, "c": company_id}
  )
  return company_id


class TestVoucherSeriesDefaults:
  async def test_column_exists_with_the_expected_default_jsonb_shape(self, session: AsyncSession) -> None:
    defaults = (
      await session.execute(
        text("""
          SELECT column_default FROM information_schema.columns
           WHERE table_schema = 'public' AND table_name = 'company_settings' AND column_name = 'default_voucher_series_per_source_type'
        """)
      )
    ).all()
    assert len(defaults) == 1
    value = defaults[0][0] or ""
    for needle in ("jsonb", "manual", "supplier_invoice_registered", "salary_payment"):
      assert needle in value

  @behind_pin("files", "src/lib/bookkeeping/voucher-series-resolver.ts", "the default series map changed")
  async def test_a_freshly_inserted_company_settings_row_gets_the_standard_series_set(self, session: AsyncSession) -> None:
    company_id = await settings_company(session)
    mapping = (
      await session.execute(text("SELECT default_voucher_series_per_source_type FROM company_settings WHERE company_id = :c"), {"c": company_id})
    ).scalar_one()
    assert (mapping["manual"], mapping["bank_transaction"], mapping["invoice_created"], mapping["invoice_paid"]) == ("A", "A", "B", "C")
    assert (mapping["supplier_invoice_registered"], mapping["supplier_invoice_paid"], mapping["salary_payment"], mapping["vat_settlement"]) == (
      "D",
      "E",
      "K",
      "M",
    )
    assert mapping == STANDARD_VOUCHER_SERIES_MAP

  async def test_accepts_user_updates_to_per_source_type_series_mapping(self, session: AsyncSession) -> None:
    company_id = await settings_company(session)
    updated = {"manual": "A", "supplier_invoice_registered": "L", "supplier_invoice_paid": "U", "salary_payment": "N"}
    await session.execute(
      text("UPDATE company_settings SET default_voucher_series_per_source_type = CAST(:m AS jsonb) WHERE company_id = :c"),
      {"m": json.dumps(updated), "c": company_id},
    )
    mapping = (
      await session.execute(text("SELECT default_voucher_series_per_source_type FROM company_settings WHERE company_id = :c"), {"c": company_id})
    ).scalar_one()
    assert mapping == updated


# ── actor-context ────────────────────────────────────────────────────────────────────────────────────────────


class TestActorContext:
  async def test_returns_none_outside_a_run_with_actor_scope(self) -> None:
    assert get_actor() is None

  async def test_exposes_the_actor_inside_the_scope_across_awaits(self) -> None:
    seen: list[CommitActor | None] = []

    async def body() -> None:
      seen.append(get_actor())
      await asyncio.sleep(0)
      seen.append(get_actor())

    await run_with_actor(CommitActor("api_key", "Test Key"), body)
    assert seen == [CommitActor("api_key", "Test Key"), CommitActor("api_key", "Test Key")]
    assert get_actor() is None

  async def test_keeps_concurrent_scopes_isolated(self) -> None:
    async def slow() -> str | None:
      await asyncio.sleep(0.005)
      actor = get_actor()
      return actor.label if actor else None

    async def fast() -> str | None:
      actor = get_actor()
      return actor.label if actor else None

    results = await asyncio.gather(run_with_actor(CommitActor("api_key", "A"), slow), run_with_actor(CommitActor("user", "B"), fast))
    assert results == ["A", "B"]

  async def test_propagates_into_nested_calls_without_parameter_threading(self) -> None:
    async def deep_read() -> CommitActor | None:
      return get_actor()

    async def middle() -> CommitActor | None:
      return await deep_read()

    assert await run_with_actor(CommitActor("agent_chat"), middle) == CommitActor("agent_chat")
