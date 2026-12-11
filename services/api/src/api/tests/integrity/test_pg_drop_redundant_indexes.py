"""Port of tests/pg/drop-redundant-indexes.pg.test.ts (20261012100500_drop_redundant_indexes.sql).

Every dropped index was redundant next to an index that stays. What has to hold after the drop is a catalog property,
so that is what this asserts:

- the dropped index is gone,
- the index that made it redundant still exists on the same table, is valid, leads with the same columns and carries
  the expected predicate,
- no foreign key lost its covering index. Postgres probes the child table once per deleted or re-keyed parent row
  (`SELECT 1 FROM child WHERE fk = $1 FOR KEY SHARE`); a foreign key with no index leading on its columns turns every
  probe into a seq scan.

Several dropped names exist only in Accounted's production (created outside the migration history). On a database
built from migrations they never existed, so their absence is trivially true here; the kept-index and foreign-key
assertions still run for their tables.
"""

from dataclasses import dataclass

import pytest
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Text

pytestmark = pytest.mark.asyncio


@dataclass(frozen=True, slots=True)
class Drop:
  index: str
  table: str
  # The index that stays and made `index` redundant.
  kept_by: str
  # Leading key columns `kept_by` must still serve: the dropped index's full key for exact duplicates and left
  # prefixes, only `user_id` for the unused (user_id, x) composites whose plain user_id index stays.
  leads: tuple[str, ...]
  # Expected pg_get_expr predicate of `kept_by`, None for a full index.
  kept_predicate: str | None
  # The dropped index was partial. A partial index never served a foreign-key probe (the probe qual does not imply
  # its predicate), so its drop cannot uncover one.
  dropped_partial: bool = False


_USER_COMPOSITES = (
  ("idx_journal_entries_user_date", "journal_entries", "idx_journal_entries_user_id"),
  ("idx_transactions_user_date", "transactions", "idx_transactions_user_id"),
  ("idx_transactions_unmatched", "transactions", "idx_transactions_user_id"),
  ("idx_transactions_user_category", "transactions", "idx_transactions_user_id"),
  ("idx_invoices_user_due_date", "invoices", "idx_invoices_user_id"),
  ("idx_invoices_user_status", "invoices", "idx_invoices_user_id"),
  ("idx_invoice_inbox_items_user_created", "invoice_inbox_items", "idx_invoice_inbox_items_user_id"),
  ("idx_suppliers_name", "suppliers", "idx_suppliers_user_id"),
  ("idx_suppliers_is_active", "suppliers", "idx_suppliers_user_id"),
  ("idx_deadlines_user_completed", "deadlines", "idx_deadlines_user_id"),
  ("idx_deadlines_user_date", "deadlines", "idx_deadlines_user_id"),
)

DROPPED: tuple[Drop, ...] = (
  # A. Non-unique exact duplicates of a unique index.
  Drop(
    "idx_account_reconciliations_latest",
    "account_reconciliations",
    "ux_account_reconciliations_active",
    ("company_id", "account_key", "through_date"),
    "(reopened_at IS NULL)",
    dropped_partial=True,
  ),
  Drop("idx_agent_profiles_company", "agent_profiles", "agent_profiles_company_id_key", ("company_id",), None),
  Drop(
    "idx_agi_period",
    "agi_declarations",
    "agi_declarations_company_id_period_year_period_month_key",
    ("company_id", "period_year", "period_month"),
    None,
  ),
  Drop(
    "idx_annual_report_profiles_period",
    "annual_report_profiles",
    "annual_report_profiles_company_period_unique",
    ("company_id", "fiscal_period_id"),
    None,
  ),
  Drop(
    "idx_annual_report_versions_period",
    "annual_report_versions",
    "annual_report_versions_number_unique",
    ("company_id", "fiscal_period_id", "version_number"),
    None,
  ),
  Drop("idx_bankid_identities_user_id", "bankid_identities", "bankid_identities_user_id_key", ("user_id",), None),
  Drop(
    "idx_booking_template_embeddings_template_id",
    "booking_template_embeddings",
    "booking_template_embeddings_template_id_key",
    ("template_id",),
    None,
  ),
  Drop(
    "idx_brand_signup_allowlist_brand_email",
    "brand_signup_allowlist",
    "brand_signup_allowlist_unique_email",
    ("brand_id", "email"),
    None,
  ),
  Drop("idx_calendar_feeds_feed_token", "calendar_feeds", "calendar_feeds_feed_token_key", ("feed_token",), None),
  Drop(
    "idx_company_invitations_token_hash",
    "company_invitations",
    "company_invitations_token_hash_key",
    ("token_hash",),
    None,
  ),
  Drop("idx_company_settings_company_id", "company_settings", "company_settings_company_id_key", ("company_id",), None),
  Drop(
    "idx_invoice_reminders_action_token",
    "invoice_reminders",
    "invoice_reminders_action_token_key",
    ("action_token",),
    None,
  ),
  Drop("idx_knowledge_documents_hash", "knowledge_documents", "knowledge_documents_content_hash_key", ("content_hash",), None),
  Drop(
    "idx_salary_worked_days_employee_date",
    "salary_worked_days",
    "idx_salary_worked_days_unique",
    ("employee_id", "work_date"),
    None,
  ),
  Drop("idx_team_invitations_token_hash", "team_invitations", "team_invitations_token_hash_key", ("token_hash",), None),
  # B. Unused left prefixes of a longer index.
  Drop("idx_audit_log_user_id", "audit_log", "idx_audit_log_actor_type", ("user_id",), None),
  Drop("idx_accrual_schedules_company", "accrual_schedules", "idx_accrual_schedules_company_status", ("company_id",), None),
  Drop(
    "idx_arsredovisning_narratives_company",
    "arsredovisning_narratives",
    "arsredovisning_narratives_unique_period",
    ("company_id",),
    None,
  ),
  Drop(
    "idx_arsredovisning_sigreq_company",
    "arsredovisning_signature_requests",
    "idx_arsredovisning_sigreq_version",
    ("company_id",),
    None,
  ),
  Drop(
    "idx_rot_rut_payout_requests_company_id",
    "rot_rut_payout_requests",
    "idx_rot_rut_payout_requests_company_status",
    ("company_id",),
    None,
  ),
  Drop("idx_sales_orders_company_id", "sales_orders", "idx_sales_orders_company_status", ("company_id",), None),
  Drop(
    "idx_tax_assessment_notices_company",
    "tax_assessment_notices",
    "tax_assessment_notices_company_period_type_date_key",
    ("company_id",),
    None,
  ),
  Drop("idx_agi_company", "agi_declarations", "agi_declarations_company_id_period_year_period_month_key", ("company_id",), None),
  # C. Unused (user_id, x) composites; the plain user_id index stays. idx_transactions_unmatched is
  # WHERE journal_entry_id IS NULL.
  *(
    Drop(index, table, kept_by, ("user_id",), None, dropped_partial=index == "idx_transactions_unmatched")
    for index, table, kept_by in _USER_COMPOSITES
  ),
)

TABLES = sorted({drop.table for drop in DROPPED})


@dataclass(frozen=True, slots=True)
class IndexRow:
  index_name: str
  table_name: str
  is_valid: bool
  key_columns: list[str]
  predicate: str | None


async def load_indexes(session: AsyncSession, tables: list[str]) -> list[IndexRow]:
  rows = await session.execute(
    text("""
      SELECT ci.relname AS index_name,
             ct.relname AS table_name,
             i.indisvalid AS is_valid,
             ARRAY(
               SELECT a.attname::text
                 FROM unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord)
                 LEFT JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
                WHERE k.ord <= i.indnkeyatts
                ORDER BY k.ord
             ) AS key_columns,
             pg_get_expr(i.indpred, i.indrelid) AS predicate
        FROM pg_index i
        JOIN pg_class ci ON ci.oid = i.indexrelid
        JOIN pg_class ct ON ct.oid = i.indrelid
        JOIN pg_namespace n ON n.oid = ct.relnamespace AND n.nspname = 'public'
       WHERE ct.relname = ANY(:tables)
    """).bindparams(bindparam("tables", type_=ARRAY(Text()))),
    {"tables": tables},
  )
  return [IndexRow(**row._asdict()) for row in rows]


def _same_set(a: list[str] | tuple[str, ...], b: list[str] | tuple[str, ...]) -> bool:
  return len(a) == len(b) and sorted(a) == sorted(b)


class TestDropRedundantIndexes:
  async def test_drops_every_redundant_index(self, session: AsyncSession) -> None:
    rows = await session.execute(
      text("""
        SELECT relname FROM pg_class
         WHERE relnamespace = 'public'::regnamespace AND relkind = 'i'
           AND relname = ANY(:names)
      """).bindparams(bindparam("names", type_=ARRAY(Text()))),
      {"names": [drop.index for drop in DROPPED]},
    )
    assert sorted(rows.scalars()) == []

  async def test_keeps_the_index_that_made_each_dropped_one_redundant_with_the_same_leading_columns(self, session: AsyncSession) -> None:
    by_name = {row.index_name: row for row in await load_indexes(session, TABLES)}
    for drop in DROPPED:
      kept = by_name.get(drop.kept_by)
      assert kept is not None, f"{drop.index}: covering index {drop.kept_by} is missing"
      assert f"{drop.kept_by}:{kept.table_name}:{kept.is_valid}" == f"{drop.kept_by}:{drop.table}:True"
      assert f"{drop.kept_by}:{','.join(kept.key_columns[: len(drop.leads)])}" == f"{drop.kept_by}:{','.join(drop.leads)}"
      assert f"{drop.kept_by}:{kept.predicate or 'none'}" == f"{drop.kept_by}:{drop.kept_predicate or 'none'}"

  async def test_leaves_every_foreign_key_a_dropped_index_served_with_a_covering_index(self, session: AsyncSession) -> None:
    fk_rows = await session.execute(
      text("""
        SELECT c.conname,
               ct.relname AS table_name,
               ARRAY(
                 SELECT a.attname::text
                   FROM unnest(c.conkey) AS k(attnum)
                   JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum
               ) AS columns
          FROM pg_constraint c
          JOIN pg_class ct ON ct.oid = c.conrelid
         WHERE c.contype = 'f'
           AND ct.relnamespace = 'public'::regnamespace
           AND ct.relname = ANY(:tables)
      """).bindparams(bindparam("tables", type_=ARRAY(Text()))),
      {"tables": TABLES},
    )
    fks = list(fk_rows)
    indexes = await load_indexes(session, TABLES)

    # A foreign key a dropped full index could serve: its columns are a leading prefix (in any order) of what the
    # dropped index led with.
    served = [
      fk
      for fk in fks
      if any(
        not drop.dropped_partial
        and drop.table == fk.table_name
        and len(fk.columns) <= len(drop.leads)
        and _same_set(fk.columns, drop.leads[: len(fk.columns)])
        for drop in DROPPED
      )
    ]
    assert len(served) > 0

    uncovered = [
      f"{fk.table_name}.{fk.conname}"
      for fk in served
      if not any(
        ix.table_name == fk.table_name
        and ix.is_valid
        and ix.predicate is None
        and _same_set(ix.key_columns[: len(fk.columns)], fk.columns)
        for ix in indexes
      )
    ]
    assert uncovered == []
