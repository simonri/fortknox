"""Port of tests/pg/scale-indexes.pg.test.ts (migrations 20261112214701 to 20261112214705, and 20261115130917).

The indexes of 2026-11-12 serve the statements they were built for. Each statement is planned the way it runs in
production, as a generic plan with its parameters unknown, with sequential scans, bitmap scans and sorts priced out,
and the plan must name the index. The tables are nearly empty here, so nothing is said about speed.

document_retry_candidates and document_backfill_candidates were SQL functions in Accounted and are python_service
statements in Fortknox (api.documents.repository); their plans are read from the repository call itself through
auto_explain (as api.tests.fixtures.nested_plans does), under plan_cache_mode = force_generic_plan, the plan a SQL
function's body got.
"""

import json
from typing import Any

import pytest
from api.documents import repository
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PLANNER_SETTINGS = ("enable_seqscan = off", "enable_bitmapscan = off", "enable_sort = off")
NO_ONE = "'00000000-0000-4000-8000-000000000001'::uuid"


def index_names(node: dict[str, Any]) -> list[str]:
  own = [node["Index Name"]] if node.get("Index Name") else []
  return own + [name for child in node.get("Plans", []) for name in index_names(child)]


async def statement_indexes(session: AsyncSession, sql: str, param_types: list[str], args: list[str]) -> list[str]:
  """The indexes in the generic plan of one statement, planned as a prepared statement with its parameters unknown."""
  savepoint = await session.begin_nested()
  try:
    for setting in PLANNER_SETTINGS:
      await session.execute(text(f"SET LOCAL {setting}"))
    await session.execute(text("SET LOCAL plan_cache_mode = force_generic_plan"))
    await session.execute(text(f"PREPARE scale_index_probe{f' ({", ".join(param_types)})' if param_types else ''} AS {sql}"))
    plan = (await session.execute(text(f"EXPLAIN (FORMAT JSON) EXECUTE scale_index_probe{f' ({", ".join(args)})' if args else ''}"))).scalar_one()
  finally:
    await savepoint.rollback()
    # A prepared statement outlives the transaction.
    await session.execute(text("DEALLOCATE scale_index_probe"))
  if isinstance(plan, str):
    plan = json.loads(plan)
  return index_names(plan[0]["Plan"])


async def call_indexes(session: AsyncSession, call: Any, before: tuple[str, ...] = ()) -> list[str]:
  """The indexes in the plans of the statements `call(session)` runs: auto_explain reports each to the client as a
  NOTICE. `before` runs in the same savepoint, which is rolled back."""
  connection = await session.connection()
  driver = (await connection.get_raw_connection()).driver_connection
  assert driver is not None
  notices: list[str] = []

  def on_notice(_conn: Any, message: Any) -> None:
    if message.message:
      notices.append(message.message)

  driver.add_log_listener(on_notice)
  savepoint = await session.begin_nested()
  try:
    for statement in before:
      await session.execute(text(statement))
    await session.execute(text("LOAD 'auto_explain'"))
    for setting in PLANNER_SETTINGS:
      await session.execute(text(f"SET LOCAL {setting}"))
    await session.execute(text("SET LOCAL plan_cache_mode = force_generic_plan"))
    for setting in ("log_min_duration = 0", "log_nested_statements = on", "log_format = json", "log_level = notice"):
      await session.execute(text(f"SET LOCAL auto_explain.{setting}"))
    fetched = await call(session)
    assert fetched.error is None
  finally:
    await savepoint.rollback()
    driver.remove_log_listener(on_notice)
  return [name for message in notices if '"Plan"' in message for name in index_names(json.loads(message[message.index("{") :])["Plan"])]


class TestDocumentAttachmentsLookupsAndCronScans:
  async def test_finds_the_document_behind_a_proxied_download_by_its_storage_path(self, session: AsyncSession) -> None:
    indexes = await statement_indexes(
      session,
      "SELECT mime_type, file_name FROM public.document_attachments WHERE storage_path = $1 LIMIT $2 OFFSET $3",
      ["text", "int", "int"],
      ["'documents/company/file.pdf'", "1", "0"],
    )
    assert "idx_document_attachments_storage_path" in indexes

  async def test_hands_the_read_cron_its_retry_shelf_oldest_stamp_first_the_reasons_a_parameter(self, session: AsyncSession) -> None:
    # "read_error = ANY (p_reasons)" is strict, which proves the index's "read_error IS NOT NULL".
    reasons = ["ai_gated", "ai_unconfigured", "partial:ai_gated", "partial:ai_unconfigured", "partial:budget"]
    indexes = await call_indexes(session, lambda s: repository.document_retry_candidates(s, reasons, 100))
    assert "idx_document_attachments_read_retry" in indexes

  async def test_finds_the_newest_untyped_read_documents_across_companies_for_the_classify_cron(self, session: AsyncSession) -> None:
    indexes = await statement_indexes(
      session,
      """SELECT company_id FROM public.document_attachments
         WHERE doc_type IS NULL AND NOT pages_read_at IS NULL AND page_count > $1
         ORDER BY created_at DESC LIMIT $2 OFFSET $3""",
      ["int", "int", "int"],
      ["0", "500", "0"],
    )
    assert "idx_document_attachments_untyped_recent" in indexes

  async def test_hands_the_read_cron_its_unread_documents_without_the_structured_archives(self, session: AsyncSession) -> None:
    dropped = (await session.execute(text("SELECT to_regclass('public.idx_document_attachments_pages_unread') IS NULL"))).scalar_one()
    assert dropped is True
    # Two indexes carry the statement's predicate; either one is a plan by its own predicate.
    indexes = await call_indexes(session, lambda s: repository.document_backfill_candidates(s, 200))
    assert any(name in ("idx_document_attachments_backfill_walk", "idx_document_attachments_backfill_unread") for name in indexes)
    # Without the narrower one (dropped, and rolled back), the plan names the walk index: its predicate is proven from
    # the statement's WHERE clause, so a predicate that drifted from the statement's would show here.
    walk_only = await call_indexes(
      session, lambda s: repository.document_backfill_candidates(s, 200), ("DROP INDEX public.idx_document_attachments_backfill_unread",)
    )
    assert "idx_document_attachments_backfill_walk" in walk_only


class TestACompanysRowsByCompany:
  async def test_locks_a_companys_bank_connections_in_id_order(self, session: AsyncSession) -> None:
    locked = await statement_indexes(session, "SELECT 1 FROM public.bank_connections WHERE company_id = $1 ORDER BY id FOR SHARE", ["uuid"], [NO_ONE])
    assert "idx_bank_connections_company_id" in locked

  async def test_reads_a_companys_mapping_rules_by_priority(self, session: AsyncSession) -> None:
    indexes = await statement_indexes(
      session,
      "SELECT * FROM public.mapping_rules WHERE company_id = $1 AND is_active = $2 ORDER BY priority DESC",
      ["uuid", "boolean"],
      [NO_ONE, "true"],
    )
    assert "idx_mapping_rules_company_priority" in indexes

  async def test_reads_a_companys_supplier_payments_from_a_date(self, session: AsyncSession) -> None:
    indexes = await statement_indexes(
      session,
      "SELECT supplier_invoice_id, transaction_id FROM public.supplier_invoice_payments WHERE company_id = $1 AND payment_date >= $2",
      ["uuid", "date"],
      [NO_ONE, "'2026-01-01'::date"],
    )
    assert "idx_supplier_invoice_payments_company_date" in indexes


class TestDocumentClassifications:
  async def test_answers_whether_documents_were_classified_before_current_or_not(self, session: AsyncSession) -> None:
    indexes = await statement_indexes(
      session, "SELECT document_id FROM public.document_classifications WHERE document_id = ANY ($1)", ["uuid[]"], [f"ARRAY[{NO_ONE}]"]
    )
    assert "idx_document_classifications_document_id" in indexes

  async def test_lists_a_companys_classifications_newest_first(self, session: AsyncSession) -> None:
    indexes = await statement_indexes(
      session,
      """SELECT id, document_id, doc_type, decided_by, created_at FROM public.document_classifications
         WHERE company_id = $1 ORDER BY created_at DESC LIMIT $2 OFFSET $3""",
      ["uuid", "int", "int"],
      [NO_ONE, "50", "0"],
    )
    assert "idx_document_classifications_company_created" in indexes


# The lookup Postgres runs per deleted parent row. Without an index on the key each one read the child table whole.
FK_CHECKS = [
  ("document_classifications", "document_id", "idx_document_classifications_document_id"),
  ("document_classifications", "company_id", "idx_document_classifications_company_created"),
  ("document_classifications", "decided_by_user_id", "idx_document_classifications_decided_by_user"),
  ("document_jobs", "company_id", "idx_document_jobs_company_id"),
  ("payment_match_log", "company_id", "idx_payment_match_log_company_id"),
  ("categorization_templates", "user_id", "idx_categorization_templates_user_id"),
  ("suggestion_log", "resolved_by", "idx_suggestion_log_resolved_by"),
  ("sie_import_chunks", "user_id", "idx_sie_import_chunks_user_id"),
  ("parties", "user_id", "idx_parties_user_id"),
  ("party_facts", "user_id", "idx_party_facts_user_id"),
]


class TestForeignKeyChecksWhenADocumentACompanyOrAUserIsDeleted:
  @pytest.mark.parametrize(("table", "key", "index"), FK_CHECKS)
  async def test_by_key(self, session: AsyncSession, table: str, key: str, index: str) -> None:
    indexes = await statement_indexes(session, f"SELECT 1 FROM ONLY public.{table} x WHERE {key} = $1 FOR KEY SHARE OF x", ["uuid"], [NO_ONE])
    assert index in indexes
