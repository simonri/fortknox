# ruff: noqa: E501 (the SQL statements are kept on single lines)
"""The triggers revision 0011_platform_schema_06 creates (with the comments 0012 adds), and the kept functions it replaces.

Every `new` trigger row of chunk platform.schema.06 (docs/port/manifest/delta.csv) exists at its head definition
(docs/port/schema/accounted_public_schema.sql), and the removed event_log_no_update is gone. Each trigger's function is
tested on its refused and allowed paths by test_pg_schema_02..05_functions (which attach a trigger only when the
database lacks it). The three functions the pin changed are exercised on the lines that changed: write_audit_log (a
party turned person, a bank row's moved booking, who the trail names), write_sie_header_audit (who) and
validate_journal_bank_anchors (a bank_line slice in its own direction). verified_actor_disagreements is called with
the expected rows of journal-entry-verified-principal.pg.test.ts that Fortknox can produce: committed_auth_role is
the database role, never Supabase's 'authenticated', so only the verified_uid_differs_from_entry_user reason fires
(DECISIONS 2026-12-02).
"""

import csv
import re
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import pytest
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  insert_cash_account,
  insert_company_member,
  insert_draft_journal_entry,
  insert_posted_journal_entry,
  insert_transaction,
  insert_user,
  refused,
  scalar,
  seed_company,
)
from api.tests.integrity.test_pg_schema_03_functions import HEAD_SCHEMA, run
from api.tests.integrity.test_pg_schema_04_functions import rows
from api.tests.integrity.test_pg_schema_05_functions import insert_customer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

DELTA = Path(__file__).resolve().parents[6] / "docs/port/manifest/delta.csv"
TRANSACTION_TRAIL_KEYS = ["amount", "cash_account_id", "company_id", "currency", "date", "description", "id", "journal_entry_id", "user_id"]


def chunk_triggers() -> list[tuple[str, str]]:
  """(table, head definition) of each new trigger row of the chunk; a key cut at 64 characters names its trigger's prefix."""
  with DELTA.open() as f:
    keys = [
      r["key"].removeprefix("trigger:")
      for r in csv.DictReader(f)
      if r["chunk"] == "platform.schema.06" and r["key"].startswith("trigger:") and r["change"] == "new"
    ]
  head = HEAD_SCHEMA.read_text()
  out = []
  for key in keys:
    table, name = key.split(".", 1)
    found = {m.group(1): m.group(0) for m in re.finditer(rf"^CREATE (?:CONSTRAINT )?TRIGGER ({re.escape(name)}\w*) .* ON public\.{table} .*;$", head, re.M)}
    assert name in found or len(found) == 1, f"{key} names {sorted(found)}"
    out.append((table, (found.get(name) or next(iter(found.values()))).rstrip(";")))
  return out


CHUNK_TRIGGERS = chunk_triggers()


def trigger_name(definition: str) -> str:
  return re.match(r"CREATE (?:CONSTRAINT )?TRIGGER (\w+)", definition).group(1)


class TestTheChunksTriggers:
  async def test_the_chunk_has_its_382_new_triggers(self) -> None:
    assert len(CHUNK_TRIGGERS) == 382

  @pytest.mark.parametrize(("table", "definition"), CHUNK_TRIGGERS, ids=[f"{t}.{trigger_name(d)}" for t, d in CHUNK_TRIGGERS])
  async def test_exists_at_its_head_definition(self, session: AsyncSession, table: str, definition: str) -> None:
    await run(session, "SELECT set_config('search_path', '', true)")
    live = await scalar(
      session, "SELECT pg_get_triggerdef(oid) FROM pg_trigger WHERE tgrelid = to_regclass(:t) AND tgname = :n", t=f"public.{table}", n=trigger_name(definition)
    )
    assert live == definition

  async def test_event_log_no_update_is_gone(self, session: AsyncSession) -> None:
    assert await scalar(session, "SELECT count(*) FROM pg_trigger WHERE tgrelid = 'public.event_log'::regclass AND tgname = 'event_log_no_update'") == 0
    assert await scalar(session, "SELECT count(*) FROM pg_trigger WHERE tgrelid = 'public.event_log'::regclass AND tgname = 'event_log_append_only'") == 1

  @pytest.mark.parametrize(
    ("table", "name"),
    [
      ("skattekonto_transactions", "audit_skattekonto_transactions_link"),
      ("transaction_voucher_links", "audit_transaction_voucher_links_moved"),
      ("transaction_voucher_links", "audit_transaction_voucher_links_removed"),
      ("transactions", "audit_transactions_anchor"),
    ],
  )
  async def test_has_its_head_comment(self, session: AsyncSession, table: str, name: str) -> None:
    comment = re.search(rf"^COMMENT ON TRIGGER {name} ON public\.{table} IS '(.*)';$", HEAD_SCHEMA.read_text(), re.M).group(1).replace("''", "'")
    live = await scalar(
      session, "SELECT obj_description(oid, 'pg_trigger') FROM pg_trigger WHERE tgrelid = to_regclass(:t) AND tgname = :n", t=f"public.{table}", n=name
    )
    assert live == comment

  @pytest.mark.parametrize("name", ["verified_actor_disagreements", "validate_journal_bank_anchors", "write_audit_log", "write_sie_header_audit"])
  async def test_is_kept_in_sql(self, session: AsyncSession, name: str) -> None:
    assert await scalar(session, "SELECT count(*) FROM pg_proc WHERE proname = :n AND pronamespace = 'public'::regnamespace", n=name) == 1

  @pytest.mark.parametrize("name", ["upsert_budget_lines_preview", "verifikat_display_amounts"])
  async def test_is_not_in_sql(self, session: AsyncSession, name: str) -> None:
    assert await scalar(session, "SELECT count(*) FROM pg_proc WHERE proname = :n AND pronamespace = 'public'::regnamespace", n=name) == 0


async def audit_rows(session: AsyncSession, table: str, record: UUID) -> list[dict]:
  result = await session.execute(
    text("SELECT action, user_id, actor_type, old_state, new_state FROM audit_log WHERE table_name = :t AND record_id = :r ORDER BY created_at, id"),
    {"t": table, "r": record},
  )
  return [dict(r) for r in result.mappings()]


async def colleague_of(session: AsyncSession, s: Seeded) -> UUID:
  colleague = await insert_user(session)
  await insert_company_member(session, s.company_id, colleague, "member")
  return colleague


async def insert_rule(session: AsyncSession, s: Seeded) -> UUID:
  return await scalar(
    session,
    "INSERT INTO mapping_rules (user_id, company_id, rule_name, rule_type, debit_account, credit_account) VALUES (:u, :c, 'Hyra', 'merchant_name', '5010', '1930') RETURNING id",
    u=s.user_id,
    c=s.company_id,
  )


class TestWriteAuditLog:
  async def test_a_party_turned_person_records_that_its_org_number_was_set_never_the_value(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer = await insert_customer(session, s)
    party = await scalar(session, "SELECT party_id FROM customers WHERE id = :c", c=customer)
    await run(session, "UPDATE customers SET customer_type = 'individual', org_number = NULL WHERE id = :c", c=customer)
    # created_at is the transaction's time, so the row is picked by what it records, not by order.
    [last] = [r for r in await audit_rows(session, "parties", party) if r["action"] == "UPDATE" and r["new_state"]["kind"] == "person"]
    assert last["old_state"]["org_number_set"] is True
    assert last["old_state"]["kind"] == "company"
    assert "org_number" not in last["old_state"]
    assert last["new_state"]["kind"] == "person"
    assert "5560125790" not in str(last)

  async def test_a_party_that_keeps_its_org_number_is_audited_with_it(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer = await insert_customer(session, s)
    party = await scalar(session, "SELECT party_id FROM customers WHERE id = :c", c=customer)
    await run(session, "UPDATE parties SET display_name = 'Nytt AB' WHERE id = :p", p=party)
    [last] = [r for r in await audit_rows(session, "parties", party) if r["action"] == "UPDATE" and r["new_state"]["display_name"] == "Nytt AB"]
    assert last["old_state"]["org_number"] == "5560125790"
    assert "org_number_set" not in last["old_state"]

  async def test_a_bank_rows_moved_booking_keeps_only_what_names_the_row_and_its_booking(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    cash = await insert_cash_account(session, s.company_id, "1930")
    entry = await insert_posted_journal_entry(session, s, voucher_number=1, lines=(Line("1930", debit_amount=700), Line("3001", credit_amount=700)))
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=700, cash_account_id=cash, journal_entry_id=entry)
    await run(session, "UPDATE transactions SET counterparty_org_number = '198001011234', counterparty_iban = 'SE4550000000058398257466' WHERE id = :t", t=tx)
    assert await audit_rows(session, "transactions", tx) == []
    async with as_user(session, s.user_id):
      await run(session, "UPDATE transactions SET journal_entry_id = NULL WHERE id = :t", t=tx)
    [row] = await audit_rows(session, "transactions", tx)
    assert (row["action"], row["user_id"], row["actor_type"]) == ("UPDATE", s.user_id, "user")
    assert sorted(row["old_state"]) == TRANSACTION_TRAIL_KEYS
    assert sorted(row["new_state"]) == TRANSACTION_TRAIL_KEYS
    assert (row["old_state"]["journal_entry_id"], row["new_state"]["journal_entry_id"]) == (str(entry), None)
    assert "198001011234" not in str(row) and "SE4550000000058398257466" not in str(row)

  async def test_the_session_user_is_named_over_the_rows_user(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    colleague = await colleague_of(session, s)
    async with as_user(session, colleague):
      rule = await insert_rule(session, s)
    [row] = await audit_rows(session, "mapping_rules", rule)
    assert (row["action"], row["user_id"], row["actor_type"]) == ("INSERT", colleague, "user")

  async def test_without_a_session_the_rows_user_is_named(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    rule = await insert_rule(session, s)
    [row] = await audit_rows(session, "mapping_rules", rule)
    assert (row["action"], row["user_id"], row["actor_type"]) == ("INSERT", s.user_id, "user")


class TestWriteSieHeaderAudit:
  async def test_the_session_user_is_named_over_the_entrys_user(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    colleague = await colleague_of(session, s)
    async with as_user(session, colleague):
      entry = await insert_draft_journal_entry(session, s)
    [row] = await audit_rows(session, "journal_entries", entry)
    assert (row["action"], row["user_id"]) == ("INSERT", colleague)

  async def test_without_a_session_the_entrys_user_is_named(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry = await insert_draft_journal_entry(session, s)
    [row] = await audit_rows(session, "journal_entries", entry)
    assert (row["action"], row["user_id"], row["actor_type"]) == ("INSERT", s.user_id, "user")


async def bank_draft(session: AsyncSession, s: Seeded, *, bank_debit: int = 0, bank_credit: int = 0) -> UUID:
  entry = await insert_draft_journal_entry(session, s)
  await run(
    session,
    "INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:e, '1930', :d, :c), (:e, '6570', :c, :d)",
    e=entry,
    d=bank_debit,
    c=bank_credit,
  )
  return entry


async def link_slice(session: AsyncSession, s: Seeded, tx: UUID, entry: UUID, amount: int) -> None:
  await run(
    session,
    "INSERT INTO transaction_voucher_links (company_id, user_id, transaction_id, journal_entry_id, allocated_amount, role) VALUES (:c, :u, :t, :e, :a, 'bank_line')",
    c=s.company_id,
    u=s.user_id,
    t=tx,
    e=entry,
    a=amount,
  )


class TestValidateJournalBankAnchors:
  async def test_a_split_slice_is_checked_in_its_own_direction(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    cash = await insert_cash_account(session, s.company_id, "1930")
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=1000, cash_account_id=cash)
    fee = await bank_draft(session, s, bank_credit=100)
    await link_slice(session, s, tx, fee, -100)
    await run(session, "SELECT public.validate_journal_bank_anchors(:c, :e)", c=s.company_id, e=fee)

  async def test_a_slice_its_verifikat_no_longer_books_that_way_is_refused(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    cash = await insert_cash_account(session, s.company_id, "1930")
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=1000, cash_account_id=cash)
    fee = await bank_draft(session, s, bank_credit=100)
    await link_slice(session, s, tx, fee, -100)
    await run(session, "UPDATE journal_entry_lines SET debit_amount = credit_amount, credit_amount = debit_amount WHERE journal_entry_id = :e", e=fee)
    async with refused(session, "BANK_ANCHOR_SETTLEMENT_CHANGED"):
      await run(session, "SELECT public.validate_journal_bank_anchors(:c, :e)", c=s.company_id, e=fee)

  async def test_the_rows_own_booking_is_checked_in_the_rows_direction(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    cash = await insert_cash_account(session, s.company_id, "1930")
    entry = await bank_draft(session, s, bank_debit=1000)
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=1000, cash_account_id=cash, journal_entry_id=entry)
    await run(session, "SELECT public.validate_journal_bank_anchors(:c, :e)", c=s.company_id, e=entry)
    await run(session, "UPDATE journal_entry_lines SET debit_amount = credit_amount, credit_amount = debit_amount WHERE journal_entry_id = :e", e=entry)
    async with refused(session, "BANK_ANCHOR_SETTLEMENT_CHANGED"):
      await run(session, "SELECT public.validate_journal_bank_anchors(:c, :e)", c=s.company_id, e=entry)
    assert tx


class TestVerifiedActorDisagreements:
  async def test_lists_a_commit_by_a_user_other_than_the_entry_user_and_nothing_else(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    colleague = await colleague_of(session, s)
    async with as_user(session, s.user_id):
      await insert_posted_journal_entry(session, s, voucher_number=1)
    async with as_user(session, colleague):
      by_colleague = await insert_posted_journal_entry(session, s, voucher_number=2)
    await insert_posted_journal_entry(session, s, voucher_number=3)
    found = await rows(session, "SELECT journal_entry_id, asserted_user_id, verified_uid, reason FROM public.verified_actor_disagreements(:c)", c=s.company_id)
    assert found == [(by_colleague, s.user_id, colleague, "verified_uid_differs_from_entry_user")]
    since = await scalar(session, "SELECT now()") + timedelta(days=1)
    assert await rows(session, "SELECT * FROM public.verified_actor_disagreements(:c, :since)", c=s.company_id, since=since) == []
