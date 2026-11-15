"""Port of tests/pg/behandlingshistorik-audit-triggers.pg.test.ts (BFNAR 2013:2 p. 9.16).

The behandlingsregler tables and the import logs write to the immutable audit_log through write_audit_log(),
learning-only updates on categorization_templates are filtered, the global payroll constants are logged without
a company, and app_releases is an append-only version log.
"""

import json
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import as_user, insert_cash_account, insert_company, insert_company_member, insert_user, refused, scalar, set_active_company, step
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


# Accounted wrote each step in a transaction of its own and ordered by created_at; the writes here go through
# step() and the audit rows are read in their order (see api.tests.fixtures.pg.step).
async def _audit_actions(session: AsyncSession, table: str, record_id: UUID) -> list[str]:
  rows = await session.execute(
    text("SELECT action FROM audit_log WHERE table_name = :t AND record_id = :r ORDER BY created_at, xmin::text::bigint"), {"t": table, "r": record_id}
  )
  return list(rows.scalars())


async def _company(session: AsyncSession) -> tuple[UUID, UUID]:
  user_id = await insert_user(session)
  return user_id, await insert_company(session, user_id)


class TestBehandlingshistorikAuditTriggers:
  async def test_logs_mapping_rules_insert_update_and_delete_with_the_company_id(self, session: AsyncSession) -> None:
    user_id, company_id = await _company(session)
    rule_id = uuid4()
    await step(
      session,
      text("""
        INSERT INTO mapping_rules (id, user_id, company_id, rule_name, rule_type, debit_account, credit_account)
        VALUES (:id, :u, :c, 'Kontorsmaterial', 'merchant_name', '6110', '1930')
      """),
      {"id": rule_id, "u": user_id, "c": company_id},
    )
    await step(session, text("UPDATE mapping_rules SET debit_account = '6540' WHERE id = :id"), {"id": rule_id})
    await step(session, text("DELETE FROM mapping_rules WHERE id = :id"), {"id": rule_id})
    rows = await session.execute(
      text("""
        SELECT action, company_id, old_state->>'debit_account', new_state->>'debit_account' FROM audit_log
        WHERE table_name = 'mapping_rules' AND record_id = :id ORDER BY created_at, xmin::text::bigint
      """),
      {"id": rule_id},
    )
    assert [tuple(r) for r in rows] == [
      ("INSERT", company_id, None, "6110"),
      ("UPDATE", company_id, "6110", "6540"),
      ("DELETE", company_id, "6540", None),
    ]

  async def test_logs_categorization_templates_rule_changes_but_not_learning_only_updates(self, session: AsyncSession) -> None:
    user_id, company_id = await _company(session)
    template_id = uuid4()
    await step(
      session,
      text("""
        INSERT INTO categorization_templates (id, user_id, company_id, counterparty_name, debit_account, credit_account)
        VALUES (:id, :u, :c, 'Spotify AB', '6540', '1930')
      """),
      {"id": template_id, "u": user_id, "c": company_id},
    )
    # Learning on every booking: occurrence_count, confidence, last_seen_date and the aliases the learning path
    # merges in the same write.
    await step(
      session,
      text("""
        UPDATE categorization_templates
        SET occurrence_count = occurrence_count + 1, confidence = 0.9, last_seen_date = CURRENT_DATE,
            counterparty_aliases = ARRAY['SPOTIFY STOCKHOLM 4711']
        WHERE id = :id
      """),
      {"id": template_id},
    )
    assert await _audit_actions(session, "categorization_templates", template_id) == ["INSERT"]

    # An account change arriving in the same write as learning columns is a behandlingsregel change and logs.
    await step(
      session,
      text("""
        UPDATE categorization_templates
        SET occurrence_count = occurrence_count + 1, credit_account = '1931',
            counterparty_aliases = ARRAY['SPOTIFY STOCKHOLM 4711', 'SPOTIFY AB']
        WHERE id = :id
      """),
      {"id": template_id},
    )
    assert await _audit_actions(session, "categorization_templates", template_id) == ["INSERT", "UPDATE"]

    await step(session, text("UPDATE categorization_templates SET debit_account = '6212' WHERE id = :id"), {"id": template_id})
    assert await _audit_actions(session, "categorization_templates", template_id) == ["INSERT", "UPDATE", "UPDATE"]

    await step(session, text("DELETE FROM categorization_templates WHERE id = :id"), {"id": template_id})
    assert await _audit_actions(session, "categorization_templates", template_id) == ["INSERT", "UPDATE", "UPDATE", "DELETE"]

  async def test_logs_booking_template_library_changes_with_the_session_user_as_actor(self, session: AsyncSession) -> None:
    """booking_template_library has no user_id column, so write_audit_log() falls back to app.current_user_id()
    (Accounted: auth.uid()): the actor is the writer the request context names."""
    user_id, company_id = await _company(session)
    await insert_company_member(session, company_id, user_id)
    await set_active_company(session, user_id, company_id)
    template_id = uuid4()
    async with as_user(session, user_id, company_id):
      await step(
        session,
        text("""
          INSERT INTO booking_template_library (id, company_id, created_by, name, lines)
          VALUES (:id, :c, :u, 'Hyra', '[{"account":"5010","side":"debit"}]'::jsonb)
        """),
        {"id": template_id, "c": company_id, "u": user_id},
      )
    rows = await session.execute(
      text("SELECT action, company_id, user_id FROM audit_log WHERE table_name = 'booking_template_library' AND record_id = :id"),
      {"id": template_id},
    )
    assert [tuple(r) for r in rows] == [("INSERT", company_id, user_id)]

  async def test_logs_a_cash_accounts_voucher_series_change_but_not_bank_sync_churn(self, session: AsyncSession) -> None:
    _, company_id = await _company(session)
    cash_account_id = await insert_cash_account(session, company_id, "1931")

    # Bank sync touches balance and name all day: no behandlingsregel, no row.
    await step(session, text("UPDATE cash_accounts SET balance = 250, name = 'Företagskort' WHERE id = :id"), {"id": cash_account_id})
    assert await _audit_actions(session, "cash_accounts", cash_account_id) == []

    # Giving the account its own verifikationsserie is a behandlingsregel, and so is clearing it back.
    await step(session, text("UPDATE cash_accounts SET voucher_series = 'M' WHERE id = :id"), {"id": cash_account_id})
    await step(session, text("UPDATE cash_accounts SET voucher_series = NULL WHERE id = :id"), {"id": cash_account_id})
    rows = await session.execute(
      text("""
        SELECT action, company_id, old_state->>'voucher_series', new_state->>'voucher_series' FROM audit_log
        WHERE table_name = 'cash_accounts' AND record_id = :id ORDER BY created_at, xmin::text::bigint
      """),
      {"id": cash_account_id},
    )
    assert [tuple(r) for r in rows] == [("UPDATE", company_id, None, "M"), ("UPDATE", company_id, "M", None)]

    async with refused(session, r"(?i)check constraint"):
      await step(session, text("UPDATE cash_accounts SET voucher_series = 'ab' WHERE id = :id"), {"id": cash_account_id})

  async def test_logs_the_global_payroll_constants_without_a_company(self, session: AsyncSession) -> None:
    config_id = uuid4()
    await step(
      session,
      text("""
        INSERT INTO salary_payroll_config (
          id, config_year, avgifter_total, avgifter_alderspension, avgifter_sjukforsakring,
          avgifter_foraldraforsakring, avgifter_efterlevandepension, avgifter_arbetsmarknad,
          avgifter_arbetsskada, avgifter_allman_loneavgift, avgifter_reduced_65plus,
          avgifter_minimum_annual, egenavgifter_total, slp_rate, prisbasbelopp, inkomstbasbelopp,
          max_pgi, sgi_ceiling, statlig_skatt_brytpunkt, traktamente_heldag, traktamente_halvdag,
          traktamente_natt, milersattning_egen_bil, milersattning_formansbil_fossil,
          milersattning_formansbil_el, kostforman_heldag, kostforman_lunch, kostforman_frukost,
          friskvard_cap, bilforman_slr, reduced_avgift_age
        ) VALUES (
          :id, 2099, 0.3142, 0.1021, 0.0355, 0.026, 0.006, 0.0264, 0.002, 0.1162, 0.1021,
          1000, 0.2897, 0.2426, 60000, 85000, 600000, 500000, 650000, 290, 145, 145, 25, 12, 9.5,
          110, 55, 55, 5000, 0.0196, 66
        )
      """),
      {"id": config_id},
    )
    await step(session, text("UPDATE salary_payroll_config SET prisbasbelopp = 61000 WHERE id = :id"), {"id": config_id})
    rows = (
      await session.execute(
        text("""
          SELECT action, company_id, new_state->>'prisbasbelopp' FROM audit_log
          WHERE table_name = 'salary_payroll_config' AND record_id = :id ORDER BY created_at, xmin::text::bigint
        """),
        {"id": config_id},
      )
    ).all()
    assert [(r[0], r[1]) for r in rows] == [("INSERT", None), ("UPDATE", None)]
    assert float(rows[1][2]) == 61000

  async def test_logs_sie_imports_and_bank_file_imports_rows_including_the_undo_status_change(self, session: AsyncSession) -> None:
    user_id, company_id = await _company(session)
    sie_id, bank_id = uuid4(), uuid4()
    await step(
      session,
      text("""
        INSERT INTO sie_imports (id, user_id, company_id, filename, file_hash, sie_type, status)
        VALUES (:id, :u, :c, 'bokio.se', :hash, 4, 'completed')
      """),
      {"id": sie_id, "u": user_id, "c": company_id, "hash": str(uuid4())},
    )
    await step(session, text("UPDATE sie_imports SET status = 'undone', replaced_at = now() WHERE id = :id"), {"id": sie_id})
    await step(
      session,
      text("""
        INSERT INTO bank_file_imports (id, user_id, company_id, filename, file_hash, file_format)
        VALUES (:id, :u, :c, 'seb.csv', :hash, 'seb')
      """),
      {"id": bank_id, "u": user_id, "c": company_id, "hash": str(uuid4())},
    )
    rows = await session.execute(
      text("SELECT action, new_state->>'status' FROM audit_log WHERE table_name = 'sie_imports' AND record_id = :id ORDER BY created_at, xmin::text::bigint"),
      {"id": sie_id},
    )
    assert [tuple(r) for r in rows] == [("INSERT", "completed"), ("UPDATE", "undone")]
    assert await _audit_actions(session, "bank_file_imports", bank_id) == ["INSERT"]

  async def test_app_releases_is_immutable(self, session: AsyncSession) -> None:
    """Accounted also checked that any signed-in user reads app_releases and only the service role writes it.
    Those are RLS policies, which Fortknox does not have (PLAN 4.1 step 4); the immutability is a trigger."""
    version = f"test-{uuid4().hex[:8]}"
    await step(session, text("INSERT INTO app_releases (version) VALUES (:v)"), {"v": version})
    assert await scalar(session, "SELECT version FROM app_releases WHERE version = :v", v=version) == version
    async with refused(session):
      await step(session, text("UPDATE app_releases SET source = 'edited' WHERE version = :v"), {"v": version})
    async with refused(session):
      await step(session, text("DELETE FROM app_releases WHERE version = :v"), {"v": version})

  async def test_accepts_guard_bypassed_and_still_refuses_an_unknown_action(self, session: AsyncSession) -> None:
    """A guard overridden with force writes its own audit row (#2366); audit_log's CHECK on action must accept it."""
    user_id, company_id = await _company(session)
    invoice_id, journal_entry_id = uuid4(), uuid4()
    await step(
      session,
      text("""
        INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, actor_type, new_state, description)
        VALUES (:u, :c, 'GUARD_BYPASSED', 'supplier_invoices', :r, 'user', CAST(:state AS jsonb), 'Duplicate-payment guard bypassed with force')
      """),
      {
        "u": user_id,
        "c": company_id,
        "r": invoice_id,
        "state": json.dumps(
          {
            "guard": "supplier_invoice_duplicate_payment",
            "reason": "force",
            "supplier_invoice_id": str(invoice_id),
            "journal_entry_id": str(journal_entry_id),
            "candidate_count": 0,
            "candidates": [],
          }
        ),
      },
    )
    rows = await session.execute(
      text("""
        SELECT action, new_state->>'guard', new_state->>'journal_entry_id' FROM audit_log
        WHERE table_name = 'supplier_invoices' AND record_id = :r
      """),
      {"r": invoice_id},
    )
    assert [tuple(r) for r in rows] == [("GUARD_BYPASSED", "supplier_invoice_duplicate_payment", str(journal_entry_id))]

    async with refused(session, "audit_log_action_check"):
      await step(
        session,
        text("INSERT INTO audit_log (user_id, company_id, action, table_name, record_id) VALUES (:u, :c, 'NOT_AN_ACTION', 'supplier_invoices', :r)"),
        {"u": user_id, "c": company_id, "r": uuid4()},
      )
