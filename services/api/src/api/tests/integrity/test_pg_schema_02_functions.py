"""The SQL functions revision 0007_platform_schema_02 keeps, and the part of erase_user_personal_data it restates.

The chunk's trigger functions (append-only guards, audit triggers, the api_keys agent-identity triggers and the two
numbering triggers) stay in SQL as sql_integrity, with the helpers they call (sql_keep). Their triggers are
platform.schema.06's rows, so each case here attaches the head trigger (docs/port/schema/accounted_public_schema.sql)
inside the test's transaction when the database does not have it yet, and exercises the function through it.
invoice_number_value_key and normalize_counterparty_key are created first because head indexes call them.
"""

import json
import re
from datetime import date
from functools import cache
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from api.parties.counterparty_key import normalize_counterparty_key
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  insert_company,
  insert_company_member,
  insert_draft_journal_entry,
  insert_posted_journal_entry,
  insert_user,
  refused,
  scalar,
  seed_company,
  step,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

HEAD_SCHEMA = Path(__file__).resolve().parents[6] / "docs/port/schema/accounted_public_schema.sql"


@cache
def head_trigger(table: str, name: str) -> str:
  m = re.search(rf"^CREATE (?:CONSTRAINT )?TRIGGER {name} .* ON public\.{table} .*;$", HEAD_SCHEMA.read_text(), re.M)
  assert m, f"{table}.{name} is not in the head schema"
  return m.group(0)


async def attach(session: AsyncSession, table: str, *names: str) -> None:
  """The head triggers on `table`, created for this transaction unless platform.schema.06 already did."""
  for name in names:
    exists = await scalar(session, "SELECT count(*) FROM pg_trigger WHERE tgrelid = to_regclass(:t) AND tgname = :n", t=f"public.{table}", n=name)
    if not exists:
      await session.execute(text(head_trigger(table, name)))


async def company(session: AsyncSession) -> tuple[UUID, UUID]:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id)
  return user_id, company_id


async def audit_rows(session: AsyncSession, table: str, record_id: UUID) -> list[tuple]:
  rows = await session.execute(
    text("SELECT action, user_id, description, actor_type FROM audit_log WHERE table_name = :t AND record_id = :r ORDER BY created_at, xmin::text::bigint"),
    {"t": table, "r": record_id},
  )
  return [tuple(r) for r in rows]


KEPT = [
  "account_reconciliation_settlements_freeze",
  "agent_identities_guard",
  "agent_identity_connector_name",
  "agent_identity_for_key",
  "agi_kvittenser_append_only",
  "api_key_is_connector",
  "api_keys_guard_service_account",
  "api_keys_revoke_agent_identity",
  "api_keys_set_agent_identity",
  "arrival_outputs_append_only",
  "arrivals_append_only",
  "asset_component_backfill_valid",
  "asset_component_has_posted_depreciation",
  "asset_net_impairment",
  "assign_pending_operation_number",
  "assign_self_billing_number",
  "audit_asset_own_development",
  "audit_collection_connection",
  "audit_collection_settlement_decision",
  "audit_company_attest_limits",
  "audit_company_attest_policies",
  "audit_company_attest_substitutes",
  "audit_development_expenditure_model",
  "invoice_number_value_key",
  "normalize_counterparty_key",
  "webhooks_sync_event_types",
]
MOVED_TO_PYTHON = [
  "account_currency_balance",
  "account_ib_in_currency",
  "account_line_amounts_from_bank_rows",
  "agent_client_family",
  "agent_telemetry_tool_label",
  "arkiv_document_rows",
  "attest_pre_groups_met",
  "arkiv_document_day",
]


class TestTheChunksFunctions:
  @pytest.mark.parametrize("name", KEPT)
  async def test_is_kept_in_sql(self, session: AsyncSession, name: str) -> None:
    assert await scalar(session, "SELECT count(*) FROM pg_proc WHERE proname = :n AND pronamespace = 'public'::regnamespace", n=name) == 1

  @pytest.mark.parametrize("name", MOVED_TO_PYTHON)
  async def test_is_not_created_in_sql(self, session: AsyncSession, name: str) -> None:
    assert await scalar(session, "SELECT count(*) FROM pg_proc WHERE proname = :n AND pronamespace = 'public'::regnamespace", n=name) == 0

  async def test_the_projects_table_and_its_trigger_are_gone(self, session: AsyncSession) -> None:
    for table in ("projects", "metered_events", "tax_table_rates"):
      assert await scalar(session, "SELECT to_regclass(:t)", t=f"public.{table}") is None


class TestIndexHelpers:
  @pytest.mark.parametrize(("number", "key"), [("001", "1"), ("1", "1"), ("F-007", "F-7"), ("2026-0100", "2026-100"), ("A", "A"), ("10", "10")])
  async def test_invoice_number_value_key_drops_leading_zeros_of_the_last_digits(self, session: AsyncSession, number: str, key: str) -> None:
    assert await scalar(session, "SELECT public.invoice_number_value_key(:n)", n=number) == key

  async def test_invoice_number_value_key_backs_the_invoice_number_index(self, session: AsyncSession) -> None:
    definition = await scalar(session, "SELECT pg_get_indexdef('public.idx_invoices_company_number_value_key'::regclass)")
    assert "invoice_number_value_key(invoice_number)" in definition

  @pytest.mark.parametrize(
    "raw",
    [
      "ICA Maxi Stockholm",
      "Swish 1234567890 Anna",
      "KORTKÖP 260112 SPOTIFY",
      "Spotify*Premium",
      "Telia Sverige AB jan 2026",
      "",
      "   ",
      "Klarna*Zalando 12/03",
    ],
  )
  async def test_normalize_counterparty_key_matches_the_python_port(self, session: AsyncSession, raw: str) -> None:
    assert await scalar(session, "SELECT public.normalize_counterparty_key(:r)", r=raw) == normalize_counterparty_key(raw)

  async def test_normalize_counterparty_key_backs_the_booked_counterparty_index(self, session: AsyncSession) -> None:
    definition = await scalar(session, "SELECT pg_get_indexdef('public.idx_transactions_booked_counterparty_key'::regclass)")
    assert "normalize_counterparty_key(" in definition


class TestAppendOnly:
  async def test_agi_kvittenser_keeps_a_receipt_as_received(self, session: AsyncSession) -> None:
    _, company_id = await company(session)
    await attach(session, "agi_kvittenser", "agi_kvittenser_append_only")
    await session.execute(
      text(
        "INSERT INTO agi_kvittenser (company_id, period_year, period_month, uuid_kvittens, receipt, recorded_by) "
        + "VALUES (:c, 2026, 9, 'k-1', '{}'::jsonb, 'cron')"
      ),
      {"c": company_id},
    )
    async with refused(session, "agi_kvittenser is append-only: UPDATE is not allowed"):
      await session.execute(text("UPDATE agi_kvittenser SET recorded_by = 'backfill' WHERE company_id = :c"), {"c": company_id})
    async with refused(session, "agi_kvittenser is append-only: DELETE is not allowed"):
      await session.execute(text("DELETE FROM agi_kvittenser WHERE company_id = :c"), {"c": company_id})
    await session.execute(text("SELECT set_config('gnubok.allow_delete', 'true', true)"))
    assert (await session.execute(text("DELETE FROM agi_kvittenser WHERE company_id = :c"), {"c": company_id})).rowcount == 1

  async def test_arrivals_and_their_outputs_cannot_change(self, session: AsyncSession) -> None:
    _, company_id = await company(session)
    await attach(session, "arrivals", "arrivals_append_only")
    await attach(session, "arrival_outputs", "arrival_outputs_append_only")
    arrival_id = await scalar(
      session,
      "INSERT INTO arrivals (company_id, source, source_ref, received_at) VALUES (:c, 'email', 'msg-1', now()) RETURNING id",
      c=company_id,
    )
    await session.execute(
      text("INSERT INTO arrival_outputs (arrival_id, company_id, output_kind, output_id, role) VALUES (:a, :c, 'document', :o, 'attachment')"),
      {"a": arrival_id, "c": company_id, "o": uuid4()},
    )
    async with refused(session, "arrivals is append-only"):
      await session.execute(text("UPDATE arrivals SET source_ref = 'msg-2' WHERE id = :a"), {"a": arrival_id})
    async with refused(session, "arrivals is append-only"):
      await session.execute(text("DELETE FROM arrivals WHERE id = :a"), {"a": arrival_id})
    async with refused(session, "arrival_outputs is append-only"):
      await session.execute(text("UPDATE arrival_outputs SET role = 'body' WHERE arrival_id = :a"), {"a": arrival_id})
    async with refused(session, "arrival_outputs is append-only"):
      await session.execute(text("DELETE FROM arrival_outputs WHERE arrival_id = :a"), {"a": arrival_id})

  async def test_arrivals_go_with_their_company(self, session: AsyncSession) -> None:
    _, company_id = await company(session)
    await attach(session, "arrivals", "arrivals_append_only")
    await attach(session, "arrival_outputs", "arrival_outputs_append_only")
    arrival_id = await scalar(
      session, "INSERT INTO arrivals (company_id, source, source_ref, received_at) VALUES (:c, 'email', 'msg-1', now()) RETURNING id", c=company_id
    )
    await session.execute(
      text("INSERT INTO arrival_outputs (arrival_id, company_id, output_kind, output_id, role) VALUES (:a, :c, 'document', :o, 'attachment')"),
      {"a": arrival_id, "c": company_id, "o": uuid4()},
    )
    await session.execute(text("SELECT set_config('gnubok.sandbox_cleanup', 'true', true)"))
    await session.execute(text("DELETE FROM companies WHERE id = :c"), {"c": company_id})
    assert await scalar(session, "SELECT count(*) FROM arrivals WHERE id = :a", a=arrival_id) == 0


class TestAccountReconciliationSettlementsFreeze:
  async def _settlement(self, session: AsyncSession) -> tuple[UUID, UUID]:
    seeded = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    await attach(session, "account_reconciliation_settlements", "trg_account_reconciliation_settlements_freeze")
    row_id = await scalar(
      session,
      "INSERT INTO account_reconciliation_settlements (company_id, settlement_id, account_number, journal_entry_id, amount, settled_by) "
      + "VALUES (:c, gen_random_uuid(), '1930', :e, 100, :u) RETURNING id",
      c=seeded.company_id,
      e=entry_id,
      u=seeded.user_id,
    )
    return seeded.user_id, row_id

  async def test_only_the_undo_stamp_may_change(self, session: AsyncSession) -> None:
    user_id, row_id = await self._settlement(session)
    async with refused(session, "append-only; only the undo stamp may change"):
      await session.execute(text("UPDATE account_reconciliation_settlements SET amount = 200 WHERE id = :i"), {"i": row_id})
    await session.execute(text("UPDATE account_reconciliation_settlements SET undone_at = now(), undone_by = :u WHERE id = :i"), {"i": row_id, "u": user_id})

  async def test_an_undone_settlement_stays_undone(self, session: AsyncSession) -> None:
    user_id, row_id = await self._settlement(session)
    await session.execute(text("UPDATE account_reconciliation_settlements SET undone_at = now(), undone_by = :u WHERE id = :i"), {"i": row_id, "u": user_id})
    async with refused(session, "an undone settlement cannot be restored"):
      await session.execute(text("UPDATE account_reconciliation_settlements SET undone_at = NULL WHERE id = :i"), {"i": row_id})
    await session.execute(text("UPDATE account_reconciliation_settlements SET undone_by = NULL WHERE id = :i"), {"i": row_id})


API_KEY = (
  "INSERT INTO api_keys (user_id, company_id, key_hash, key_prefix, name, client, refresh_token_hash) "
  + "VALUES (:u, :c, :h, 'gnubok_sk_t', :n, :cl, :r) RETURNING id"
)


async def insert_key(
  session: AsyncSession, user_id: UUID, company_id: UUID | None, *, name: str = "CI", client: str | None = None, refresh: str | None = None
) -> UUID:
  return await scalar(session, API_KEY, u=user_id, c=company_id, h=uuid4().hex, n=name, cl=client, r=refresh)


async def identity_of(session: AsyncSession, key_id: UUID) -> tuple | None:
  row = await session.execute(
    text(
      "SELECT ai.id, ai.kind, ai.client, ai.display_name, ai.revoked_at FROM api_keys k JOIN agent_identities ai ON ai.id = k.agent_identity_id WHERE k.id = :k"
    ),
    {"k": key_id},
  )
  return row.one_or_none()


class TestAgentIdentities:
  async def _setup(self, session: AsyncSession) -> tuple[UUID, UUID]:
    user_id, company_id = await company(session)
    await attach(session, "api_keys", "api_keys_set_agent_identity", "api_keys_revoke_agent_identity", "api_keys_guard_service_account")
    await attach(session, "agent_identities", "agent_identities_guard")
    return user_id, company_id

  async def test_a_key_gets_an_api_key_identity_named_after_it(self, session: AsyncSession) -> None:
    user_id, company_id = await self._setup(session)
    identity = await identity_of(session, await insert_key(session, user_id, company_id, name="  Bokföringsrobot "))
    assert identity is not None and identity[1:4] == ("api_key", None, "Bokföringsrobot")
    unnamed = await identity_of(session, await insert_key(session, user_id, company_id, name=" "))
    assert unnamed is not None and unnamed[3] == "API-nyckel"

  async def test_connector_keys_of_one_client_share_a_connector_identity(self, session: AsyncSession) -> None:
    user_id, _ = await self._setup(session)
    first = await identity_of(session, await insert_key(session, user_id, None, name="MCP-klient (OAuth)", client="claude"))
    second = await identity_of(session, await insert_key(session, user_id, None, name="x", client="claude", refresh="hash"))
    other = await identity_of(session, await insert_key(session, user_id, None, name="MCP-klient (OAuth)", client="chatgpt"))
    assert first is not None and second is not None and other is not None
    assert first[0] == second[0] != other[0]
    assert (first[1], first[3], other[3]) == ("connector", "Claude", "ChatGPT")

  async def test_a_registered_client_is_named_by_its_registration(self, session: AsyncSession) -> None:
    user_id, _ = await self._setup(session)
    registration = await scalar(
      session,
      "INSERT INTO oauth_client_registrations (user_id, client_name, redirect_uri) VALUES (:u, 'Min Agent', 'https://agent.example/cb') RETURNING id",
      u=user_id,
    )
    identity = await identity_of(session, await insert_key(session, user_id, None, name="MCP-klient (OAuth)", client=f"registered:{registration}"))
    assert identity is not None and identity[3] == "Min Agent"
    assert await scalar(session, "SELECT public.agent_identity_connector_name('cursor_deeplink')") == "Cursor"
    assert await scalar(session, "SELECT public.agent_identity_connector_name(:c)", c=f"registered:{uuid4()}") == "AI-anslutning"

  async def test_api_key_is_connector(self, session: AsyncSession) -> None:
    assert await scalar(session, "SELECT public.api_key_is_connector('MCP-klient (OAuth)', NULL, NULL)") is True
    assert await scalar(session, "SELECT public.api_key_is_connector('CI', 'hash', NULL)") is True
    assert await scalar(session, "SELECT public.api_key_is_connector('CI', NULL, NULL)") is False
    assert await scalar(session, "SELECT public.api_key_is_connector('MCP-klient (OAuth)', 'hash', gen_random_uuid())") is False

  async def test_a_session_cannot_set_the_identity(self, session: AsyncSession) -> None:
    user_id, company_id = await self._setup(session)
    key_id = await insert_key(session, user_id, company_id)
    other = await scalar(session, "INSERT INTO agent_identities (sponsor_user_id, kind, display_name) VALUES (:u, 'api_key', 'Annan') RETURNING id", u=user_id)
    async with as_user(session, user_id, company_id):
      async with refused(session, "agent_identity_id is set by the database, never from a user session"):
        await session.execute(text("UPDATE api_keys SET agent_identity_id = :a WHERE id = :k"), {"a": other, "k": key_id})

  async def test_revoking_the_last_key_revokes_its_identity(self, session: AsyncSession) -> None:
    user_id, company_id = await self._setup(session)
    key_id = await insert_key(session, user_id, company_id)
    await session.execute(text("UPDATE api_keys SET revoked_at = now() WHERE id = :k"), {"k": key_id})
    identity = await identity_of(session, key_id)
    assert identity is not None and identity[4] is not None

  async def test_a_connector_identity_outlives_one_of_its_keys(self, session: AsyncSession) -> None:
    user_id, _ = await self._setup(session)
    first = await insert_key(session, user_id, None, name="MCP-klient (OAuth)", client="claude")
    await insert_key(session, user_id, None, name="MCP-klient (OAuth)", client="claude")
    await session.execute(text("UPDATE api_keys SET revoked_at = now() WHERE id = :k"), {"k": first})
    identity = await identity_of(session, first)
    assert identity is not None and identity[4] is None

  async def test_the_identity_guard_fixes_sponsor_and_finality(self, session: AsyncSession) -> None:
    user_id, company_id = await self._setup(session)
    identity = await identity_of(session, await insert_key(session, user_id, company_id))
    assert identity is not None
    async with refused(session, "sponsor, kind, client and service account are fixed"):
      await session.execute(text("UPDATE agent_identities SET kind = 'routine' WHERE id = :i"), {"i": identity[0]})
    await session.execute(text("UPDATE agent_identities SET revoked_at = now() WHERE id = :i"), {"i": identity[0]})
    async with refused(session, "a revoked agent identity is final"):
      await session.execute(text("UPDATE agent_identities SET revoked_at = NULL WHERE id = :i"), {"i": identity[0]})

  async def test_a_service_account_key_is_minted_outside_a_session_for_its_sponsor(self, session: AsyncSession) -> None:
    user_id, company_id = await self._setup(session)
    account_id = await scalar(
      session,
      "INSERT INTO service_accounts (company_id, sponsor_user_id, name, created_by) VALUES (:c, :u, 'Lönerobot', :u) RETURNING id",
      c=company_id,
      u=user_id,
    )
    mint = "INSERT INTO api_keys (user_id, company_id, key_hash, key_prefix, name, service_account_id) VALUES (:u, :c, :h, 'gnubok_sk_t', 'k', :s) RETURNING id"
    async with as_user(session, user_id, company_id):
      async with refused(session, "service-account keys are minted only through the service-account API"):
        await session.execute(text(mint), {"u": user_id, "c": company_id, "h": uuid4().hex, "s": account_id})
    other = await insert_user(session)
    async with refused(session, "a service-account key belongs to its sponsor and its company"):
      await session.execute(text(mint), {"u": other, "c": company_id, "h": uuid4().hex, "s": account_id})
    key_id = await scalar(session, mint, u=user_id, c=company_id, h=uuid4().hex, s=account_id)
    identity = await identity_of(session, key_id)
    assert identity is not None and identity[1:4] == ("service_account", None, "Lönerobot")
    async with refused(session, "service_account_id is fixed when the key is minted"):
      await session.execute(text("UPDATE api_keys SET service_account_id = NULL WHERE id = :k"), {"k": key_id})


class TestNumbering:
  async def test_pending_operations_are_numbered_per_company_in_staging_order(self, session: AsyncSession) -> None:
    a_user, a = await company(session)
    b_user, b = await company(session)
    await attach(session, "pending_operations", "pending_operations_assign_number")
    stage = (
      "INSERT INTO pending_operations (user_id, company_id, operation_type, title, params) "
      + "VALUES (:u, :c, 'create_supplier', 'x', '{}') RETURNING operation_number"
    )
    numbers = [await scalar(session, stage, u=u, c=c) for u, c in [(a_user, a), (a_user, a), (b_user, b), (a_user, a), (b_user, b)]]
    assert numbers == [1, 2, 1, 3, 2]
    assert await scalar(session, "SELECT last_number FROM pending_operation_sequences WHERE company_id = :c", c=a) == 3

  async def test_self_billed_supplier_invoices_take_the_next_number_of_the_series(self, session: AsyncSession) -> None:
    user_id, company_id = await company(session)
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id, entity_type) VALUES (:c, :u, 'aktiebolag')"), {"c": company_id, "u": user_id}
    )
    supplier_id = await scalar(
      session,
      "INSERT INTO suppliers (user_id, company_id, name, supplier_type, country) VALUES (:u, :c, 'Odlare AB', 'swedish_business', 'SE') RETURNING id",
      u=user_id,
      c=company_id,
    )
    await attach(session, "supplier_invoices", "assign_self_billing_number")
    insert = (
      "INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, invoice_date, due_date, subtotal, vat_amount, total, "
      + "is_self_billed, self_billing_agreement_ref, self_billing_snapshot{extra}) "
      + "VALUES (:u, :c, :s, :n, '2026-08-01', '2026-08-31', 0, 0, 0, true, 'Avtal 1', '{{}}'::jsonb{extra_values}) "
      + "RETURNING self_billing_number, supplier_invoice_number"
    )
    plain = insert.format(extra="", extra_values="")
    first = (await session.execute(text(plain), {"u": user_id, "c": company_id, "s": supplier_id, "n": 1})).one()
    second = (await session.execute(text(plain), {"u": user_id, "c": company_id, "s": supplier_id, "n": 2})).one()
    assert (tuple(first), tuple(second)) == ((1, "SF-001"), (2, "SF-002"))
    async with refused(session, "SI_SELF_BILL_NUMBER_ASSIGNED"):
      await session.execute(
        text(insert.format(extra=", supplier_invoice_number", extra_values=", 'EGET-1'")), {"u": user_id, "c": company_id, "s": supplier_id, "n": 3}
      )


class TestAudit:
  async def test_attest_policy_limits_and_substitutes_are_audited(self, session: AsyncSession) -> None:
    user_id, company_id = await company(session)
    other = await insert_user(session)
    await attach(session, "company_attest_policies", "audit_company_attest_policies_insert", "audit_company_attest_policies_update")
    await attach(
      session, "company_attest_limits", "audit_company_attest_limits_insert", "audit_company_attest_limits_update", "audit_company_attest_limits_delete"
    )
    await attach(session, "company_attest_substitutes", "audit_company_attest_substitutes")
    await step(session, text("INSERT INTO company_attest_policies (company_id, updated_by) VALUES (:c, :u)"), {"c": company_id, "u": user_id})
    await step(session, text("UPDATE company_attest_policies SET threshold_amount = 5000 WHERE company_id = :c"), {"c": company_id})
    assert [r[:3] for r in await audit_rows(session, "company_attest_policies", company_id)] == [
      ("INSERT", user_id, "Created attest policy"),
      ("UPDATE", user_id, "Updated attest policy"),
    ]
    limit_id = uuid4()
    await step(
      session,
      text("INSERT INTO company_attest_limits (id, company_id, user_id, max_amount_sek, updated_by) VALUES (:i, :c, :u, 1000, :u)"),
      {"i": limit_id, "c": company_id, "u": user_id},
    )
    await session.execute(text("SELECT set_config('gnubok.attest_limit_actor', :a, true)"), {"a": str(other)})
    await step(session, text("DELETE FROM company_attest_limits WHERE id = :i"), {"i": limit_id})
    assert [r[:3] for r in await audit_rows(session, "company_attest_limits", limit_id)] == [
      ("INSERT", user_id, "Set attest limit"),
      ("DELETE", other, "Removed attest limit"),
    ]
    substitute_id = uuid4()
    await step(
      session,
      text(
        "INSERT INTO company_attest_substitutes (id, company_id, user_id, substitute_user_id, starts_on, ends_on, created_by) "
        + "VALUES (:i, :c, :u, :o, '2026-07-01', '2026-07-31', :u)"
      ),
      {"i": substitute_id, "c": company_id, "u": user_id, "o": other},
    )
    assert [r[:3] for r in await audit_rows(session, "company_attest_substitutes", substitute_id)] == [("INSERT", user_id, "Added attest substitute")]

  async def test_the_development_expenditure_model_change_is_audited_as_the_acting_user(self, session: AsyncSession) -> None:
    user_id, company_id = await company(session)
    await attach(session, "companies", "audit_development_expenditure_model")
    async with as_user(session, user_id, company_id):
      await session.execute(text("UPDATE companies SET development_expenditure_model = 'capitalise' WHERE id = :c"), {"c": company_id})
    rows = await audit_rows(session, "companies", company_id)
    assert ("UPDATE", user_id, "Model for internally generated intangible assets changed (K3 18.7)", "user") in rows

  async def test_marking_an_asset_as_own_development_is_audited(self, session: AsyncSession) -> None:
    user_id, company_id = await company(session)
    await attach(session, "assets", "audit_asset_own_development")
    asset_id = await scalar(
      session,
      "INSERT INTO assets (user_id, company_id, name, category, acquisition_date, acquisition_cost, salvage_value, useful_life_months, "
      + "depreciation_method, bas_asset_account, bas_accumulated_account, bas_expense_account) "
      + "VALUES (:u, :c, 'Plattform', 'immaterial', '2026-01-01', 100000, 0, 60, 'linear', '1010', '1019', '7810') RETURNING id",
      u=user_id,
      c=company_id,
    )
    await session.execute(text("UPDATE assets SET own_development = true WHERE id = :a"), {"a": asset_id})
    rows = await audit_rows(session, "assets", asset_id)
    assert ("UPDATE", user_id, "Asset marked as own development (K3 18.7; the fond för utvecklingsutgifter follows it)", "user") in rows

  async def test_collection_connections_and_settlement_decisions_are_audited(self, session: AsyncSession) -> None:
    user_id, company_id = await company(session)
    await attach(session, "collection_connections", "audit_collection_connections", "audit_collection_connections_rules")
    await attach(session, "collection_settlements", "audit_collection_settlement_decision")
    connection_id = uuid4()
    await step(
      session,
      text(
        "INSERT INTO collection_connections (id, company_id, user_id, route, provider_ref, display_name, catalogue_terms_version, consented_by, consented_at) "
        + "VALUES (:i, :c, :u, 'fake', 'fake', 'Inkasso', 'v1', :u, now())"
      ),
      {"i": connection_id, "c": company_id, "u": user_id},
    )
    await step(session, text("UPDATE collection_connections SET minimum_amount = 250 WHERE id = :i"), {"i": connection_id})
    await step(session, text("UPDATE collection_connections SET display_name = 'Inkasso AB' WHERE id = :i"), {"i": connection_id})
    rows = await audit_rows(session, "collection_connections", connection_id)
    assert [r[:3] for r in rows] == [
      ("INSERT", user_id, "Created collection_connections record"),
      ("UPDATE", user_id, "Updated collection_connections record"),
    ]
    settlement_id = await scalar(
      session,
      "INSERT INTO collection_settlements (company_id, connection_id, provider_settlement_ref, payment_date, amount, currency, provider_status_ok) "
      + "VALUES (:c, :k, 'S-1', '2026-08-01', 500, 'SEK', true) RETURNING id",
      c=company_id,
      k=connection_id,
    )
    await session.execute(
      text("UPDATE collection_settlements SET status = 'ignored', ignored_reason = 'Bokförd för hand', ignored_by = :u, ignored_at = now() WHERE id = :i"),
      {"i": settlement_id, "u": user_id},
    )
    assert [r[:3] for r in await audit_rows(session, "collection_settlements", settlement_id)] == [
      ("UPDATE", user_id, "Collections payout marked as handled elsewhere: Bokförd för hand")
    ]


class TestWebhooksSyncEventTypes:
  """Ported early from platform.schema.06 with its trigger: webhooks.event_types is NOT NULL and only it fills it."""

  async def _webhook(self, session: AsyncSession, event_type: str | None, event_types: list[str] | None) -> UUID:
    _, company_id = await company(session)
    return await scalar(
      session,
      "INSERT INTO webhooks (company_id, name, event_type, event_types, webhook_url, secret) "
      + "VALUES (:c, 'n', :t, CAST(:ts AS text[]), 'https://example.com/hook', 's') RETURNING id",
      c=company_id,
      t=event_type,
      ts=event_types,
    )

  async def _types(self, session: AsyncSession, webhook_id: UUID) -> tuple:
    return tuple((await session.execute(text("SELECT event_type, event_types FROM webhooks WHERE id = :i"), {"i": webhook_id})).one())

  async def test_a_single_event_type_becomes_the_list(self, session: AsyncSession) -> None:
    webhook_id = await self._webhook(session, "invoice.paid", None)
    assert await self._types(session, webhook_id) == ("invoice.paid", ["invoice.paid"])

  async def test_a_list_names_its_first_type_as_the_event_type(self, session: AsyncSession) -> None:
    webhook_id = await self._webhook(session, None, ["invoice.sent", "invoice.paid"])
    assert await self._types(session, webhook_id) == ("invoice.sent", ["invoice.sent", "invoice.paid"])

  async def test_changing_one_side_follows_on_the_other(self, session: AsyncSession) -> None:
    webhook_id = await self._webhook(session, "invoice.paid", None)
    await session.execute(text("UPDATE webhooks SET event_type = 'invoice.sent' WHERE id = :i"), {"i": webhook_id})
    assert await self._types(session, webhook_id) == ("invoice.sent", ["invoice.sent"])
    await session.execute(text("UPDATE webhooks SET event_types = ARRAY['invoice.created', 'invoice.paid'] WHERE id = :i"), {"i": webhook_id})
    assert await self._types(session, webhook_id) == ("invoice.created", ["invoice.created", "invoice.paid"])
    await session.execute(text("UPDATE webhooks SET event_types = ARRAY['invoice.paid', 'invoice.created'] WHERE id = :i"), {"i": webhook_id})
    assert await self._types(session, webhook_id) == ("invoice.created", ["invoice.paid", "invoice.created"])


class TestAssetHelpers:
  async def test_asset_component_backfill_valid_validates_a_backfill_element_the_way_the_old_schema_did(self, session: AsyncSession) -> None:
    values = [
      {"name": "a", "cost": 100, "useful_life_months": 60},
      {"name": "a", "cost": "x", "useful_life_months": 60},
      {"name": "a", "cost": 100, "useful_life_months": 60, "salvage_value": 200},
      {"name": "a", "cost": 0, "useful_life_months": 60},
    ]
    results = [await scalar(session, "SELECT public.asset_component_backfill_valid(CAST(:v AS jsonb))", v=json.dumps(v)) for v in values]
    assert results == [True, False, False, False]

  async def _asset(self, session: AsyncSession, seeded: Seeded) -> UUID:
    return await scalar(
      session,
      "INSERT INTO assets (user_id, company_id, name, category, acquisition_date, acquisition_cost, salvage_value, useful_life_months, "
      + "depreciation_method, bas_asset_account, bas_accumulated_account, bas_expense_account) "
      + "VALUES (:u, :c, 'Maskin', 'machinery', '2026-01-01', 100000, 0, 60, 'linear', '1210', '1219', '7832') RETURNING id",
      u=seeded.user_id,
      c=seeded.company_id,
    )

  async def _component(self, session: AsyncSession, seeded: Seeded, asset_id: UUID) -> UUID:
    return await scalar(
      session,
      "INSERT INTO asset_components (user_id, company_id, asset_id, name, cost, useful_life_months, acquisition_date) "
      + "VALUES (:u, :c, :a, 'Motor', 50000, 60, '2026-01-01') RETURNING id",
      u=seeded.user_id,
      c=seeded.company_id,
      a=asset_id,
    )

  async def _adjustment(self, session: AsyncSession, seeded: Seeded, asset_id: UUID, component_id: UUID | None, kind: str, amount: int, entry_id: UUID) -> None:
    await session.execute(
      text(
        "INSERT INTO asset_value_adjustments (user_id, company_id, asset_id, component_id, kind, adjustment_date, fiscal_period_id, amount, "
        + "reason, expense_account, accumulated_account, journal_entry_id) "
        + "VALUES (:u, :c, :a, :k, :kind, '2026-06-01', :fp, :amount, 'Nedskrivning', '7730', '1218', :je)"
      ),
      {
        "u": seeded.user_id,
        "c": seeded.company_id,
        "a": asset_id,
        "k": component_id,
        "kind": kind,
        "fp": seeded.fiscal_period_id,
        "amount": amount,
        "je": entry_id,
      },
    )

  async def _schedule(self, session: AsyncSession, seeded: Seeded, asset_id: UUID, component_id: UUID, entry_id: UUID | None) -> None:
    schedule_id = await scalar(
      session,
      "INSERT INTO depreciation_schedules (user_id, company_id, asset_id, fiscal_period_id, planned_depreciation, journal_entry_id, posted_at) "
      + "VALUES (:u, :c, :a, :fp, 1000, :je, CASE WHEN CAST(:je AS uuid) IS NOT NULL THEN now() END) RETURNING id",
      u=seeded.user_id,
      c=seeded.company_id,
      a=asset_id,
      fp=seeded.fiscal_period_id,
      je=entry_id,
    )
    await session.execute(
      text("INSERT INTO depreciation_schedule_components (schedule_id, component_id, company_id, amount) VALUES (:s, :k, :c, 1000)"),
      {"s": schedule_id, "k": component_id, "c": seeded.company_id},
    )

  async def test_an_asset_without_posted_adjustments_has_no_impairment_or_posted_depreciation(self, session: AsyncSession) -> None:
    assert await scalar(session, "SELECT public.asset_net_impairment(gen_random_uuid(), NULL)") == 0
    assert await scalar(session, "SELECT public.asset_component_has_posted_depreciation(gen_random_uuid())") is False

  async def test_net_impairment_nets_posted_impairments_against_posted_reversals_per_component(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    asset_id = await self._asset(session, seeded)
    other_asset_id = await self._asset(session, seeded)
    component_id = await self._component(session, seeded, asset_id)
    posted = [await insert_posted_journal_entry(session, seeded, voucher_number=n) for n in (1, 2, 3, 4)]
    draft = await insert_draft_journal_entry(session, seeded)
    await self._adjustment(session, seeded, asset_id, component_id, "impairment", 1000, posted[0])
    await self._adjustment(session, seeded, asset_id, component_id, "impairment_reversal", 300, posted[1])
    await self._adjustment(session, seeded, asset_id, component_id, "impairment", 500, draft)
    await self._adjustment(session, seeded, asset_id, None, "impairment", 200, posted[2])
    await self._adjustment(session, seeded, other_asset_id, None, "impairment", 400, posted[3])

    net = "SELECT public.asset_net_impairment(:a, CAST(:k AS uuid))"
    assert await scalar(session, net, a=asset_id, k=component_id) == 700
    assert await scalar(session, net, a=asset_id, k=None) == 200
    assert await scalar(session, net, a=other_asset_id, k=None) == 400

  async def test_a_component_has_posted_depreciation_through_a_posted_schedule_or_a_posted_adjustment(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    asset_id, unposted_asset_id = await self._asset(session, seeded), await self._asset(session, seeded)
    scheduled, adjusted, draft_adjusted = [await self._component(session, seeded, asset_id) for _ in range(3)]
    unposted = await self._component(session, seeded, unposted_asset_id)
    posted_schedule_entry, adjustment_entry = [await insert_posted_journal_entry(session, seeded, voucher_number=n) for n in (1, 2)]
    await self._schedule(session, seeded, asset_id, scheduled, posted_schedule_entry)
    await self._schedule(session, seeded, unposted_asset_id, unposted, None)
    await self._adjustment(session, seeded, asset_id, adjusted, "impairment", 1000, adjustment_entry)
    await self._adjustment(session, seeded, asset_id, draft_adjusted, "impairment", 1000, await insert_draft_journal_entry(session, seeded))

    results = [await scalar(session, "SELECT public.asset_component_has_posted_depreciation(:k)", k=k) for k in (scheduled, unposted, adjusted, draft_adjusted)]
    assert results == [True, False, True, False]


class TestErasureReachesThisChunksTables:
  async def test_erases_the_psu_ids_of_the_persons_signings_and_keeps_everyone_elses(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    other_id = await insert_user(session)
    company_id = await insert_company(session, other_id, name="PSU Erasure AB")
    await insert_company_member(session, company_id, other_id)
    await insert_company_member(session, company_id, user_id, "member")

    async def signing(submitted_by: UUID, signed_by: UUID | None) -> UUID:
      batch_id = await scalar(
        session,
        "INSERT INTO payment_order_batches (company_id, user_id, signer_user_id, provider, signing_target, order_count, total_amount, currency) "
        + "VALUES (:c, :u, :s, 'open_payments', 'payment', 1, 1000, 'SEK') RETURNING id",
        c=company_id,
        u=submitted_by,
        s=signed_by,
      )
      await session.execute(text("INSERT INTO payment_batch_psus (batch_id, company_id, psu_id_enc) VALUES (:b, :c, 'enc')"), {"b": batch_id, "c": company_id})
      return batch_id

    submitted = await signing(user_id, None)
    signed = await signing(other_id, user_id)
    unrelated = await signing(other_id, other_id)
    for u in (user_id, other_id):
      await session.execute(text("INSERT INTO payment_signers (user_id, personal_number_enc) VALUES (:u, 'enc')"), {"u": u})

    await session.execute(text("SELECT erase_user_personal_data(:u)"), {"u": user_id})

    left = "SELECT count(*) FROM payment_batch_psus WHERE batch_id = :b"
    assert [await scalar(session, left, b=b) for b in (submitted, signed, unrelated)] == [0, 0, 1]
    assert await scalar(session, "SELECT count(*) FROM payment_order_batches WHERE id = :b", b=submitted) == 1
    assert await scalar(session, "SELECT count(*) FROM payment_signers WHERE user_id = :u", u=user_id) == 0
    assert await scalar(session, "SELECT count(*) FROM payment_signers WHERE user_id = :u", u=other_id) == 1

  async def test_keeps_the_name_of_who_reversed_an_entry_with_the_company_until_the_bevarandetid_ends(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    reverser = await insert_user(session)
    await insert_company_member(session, seeded.company_id, reverser, "member")
    await session.execute(
      text(
        "INSERT INTO profiles (id, email, full_name) VALUES (:u, 'kim@example.se', 'Kim Rättare') "
        + "ON CONFLICT (id) DO UPDATE SET full_name = EXCLUDED.full_name, email = EXCLUDED.email"
      ),
      {"u": reverser},
    )
    original = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    await insert_posted_journal_entry(
      session,
      seeded,
      voucher_number=2,
      user_id=reverser,
      reverses_id=original,
      lines=(Line("1930", credit_amount=1000), Line("3001", debit_amount=1000)),
    )

    await session.execute(text("SELECT erase_user_personal_data(:u)"), {"u": reverser})

    row = (
      await session.execute(
        text("SELECT full_name, email, retention_expires_at FROM rattelse_actor_names WHERE company_id = :c AND user_id = :u"),
        {"c": seeded.company_id, "u": reverser},
      )
    ).one()
    assert tuple(row) == ("Kim Rättare", "kim@example.se", date(2034, 1, 1))
