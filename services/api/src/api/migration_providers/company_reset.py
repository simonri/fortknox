"""The migration reset of a company: `get_company_migration_reset_eligibility`, `reset_company_for_migration`,
`support_reset_company_for_migration` and their helper `company_migration_reset_snapshot` (db_objects: import_export,
python_service).

A company whose first migration went wrong starts over: the source is archived with every record it owns, write-closed
from then on by the kept block_migration_reset_source_* triggers, and an empty replacement takes over its settings,
members, inbox, domains, invitations, provider consents and entitlements.

Statement for statement the SQL functions. Each reset runs in a savepoint of the caller's transaction (the function was
one statement), so a failure leaves neither the archive nor a replacement. The support override, a transaction-local
setting in SQL, is an argument here: it can reach nothing but its one call.
"""

import json
from dataclasses import replace
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.chart_seed import seed_chart_of_accounts
from api.common.db import DBContext, current_db_context, set_session_context
from api.companies.create_company import sync_team_to_company
from api.teams.service import ensure_user_team

WINDOW_DAYS: Final = 90
"""How long after creation the owner can reset without support."""

# Every existing row that can change eligibility, in the SQL's locking order. New child inserts wait on the source
# company's own lock through their company_id foreign key.
_LOCKED_BEFORE_WHATSAPP_MESSAGES: Final = (
  "company_members",
  "fiscal_periods",
  "journal_entries",
  "sie_imports",
  "bank_file_imports",
  "skattekonto_file_imports",
  "agi_declarations",
  "salary_runs",
  "arsredovisning_submissions",
  "rot_rut_payout_requests",
  "skatteverket_api_audit_log",
  "bank_connections",
  "company_inboxes",
  "company_inbound_domains",
  "company_sending_domains",
  "company_invitations",
  "receipts",
  "invoice_inbox_items",
  "operations",
  "pending_operations",
  "invoice_deliveries",
  "stripe_payouts",
  "stripe_payment_events",
  "webshop_orders",
  "customers",
  "suppliers",
  "invoices",
  "supplier_invoices",
  "whatsapp_conversations",
)
_LOCKED_AFTER_WHATSAPP_MESSAGES: Final = (
  "provider_consents",
  "company_subscriptions",
  "company_capability_config",
  "capability_grants",
)
_LOCKED_INTEGRATIONS: Final = (
  "stripe_connections",
  "woocommerce_connections",
  "shopify_connections",
  "skatteverket_tokens",
  "skatteverket_company_connections",
  "recurring_invoice_schedules",
  "accrual_schedule_installments",
)

_COUNTS = """
  SELECT
    (SELECT count(*) FROM journal_entries WHERE company_id = :c) AS journal_entries,
    (SELECT count(*) FROM journal_entry_lines line JOIN journal_entries entry ON entry.id = line.journal_entry_id
      WHERE entry.company_id = :c) AS journal_entry_lines,
    (SELECT count(*) FROM journal_entries
      WHERE company_id = :c AND status IN ('posted', 'reversed') AND source_type IN ('import', 'opening_balance')) AS committed_import_entries,
    (SELECT count(*) FROM transactions WHERE company_id = :c) AS transactions,
    (SELECT count(*) FROM fiscal_periods WHERE company_id = :c) AS fiscal_periods,
    (SELECT count(*) FROM document_attachments WHERE company_id = :c) AS documents,
    (SELECT count(*) FROM voucher_sequences WHERE company_id = :c) AS voucher_sequences,
    (SELECT count(*) FROM sie_imports WHERE company_id = :c) AS sie_imports,
    (SELECT count(*) FROM bank_file_imports WHERE company_id = :c) AS bank_file_imports,
    (SELECT count(*) FROM skattekonto_file_imports WHERE company_id = :c) AS skattekonto_file_imports,
    (SELECT count(*) FROM customers WHERE company_id = :c) AS customers,
    (SELECT count(*) FROM suppliers WHERE company_id = :c) AS suppliers,
    (SELECT count(*) FROM invoices WHERE company_id = :c) AS invoices,
    (SELECT count(*) FROM supplier_invoices WHERE company_id = :c) AS supplier_invoices,
    (SELECT count(*) FROM bank_connections WHERE company_id = :c) AS bank_connections
"""

_LOCKED_PERIODS = """
  SELECT
    (SELECT count(*) FROM fiscal_periods
      WHERE company_id = :c AND (is_closed = true OR locked_at IS NOT NULL OR closed_externally = true))
    + (SELECT count(*) FROM company_settings WHERE company_id = :c AND bookkeeping_locked_through IS NOT NULL)
"""

# A live PSD2 connection can be selected by the sync cron and import transactions without an interactive session.
_LIVE_BANK_CONNECTIONS = "SELECT count(*) FROM bank_connections WHERE company_id = :c AND status IN ('pending', 'pending_selection', 'active')"

# A durable SIE job that has not reached a terminal state, or a period held by an import.
_DURABLE_IMPORT_RUNNING = """
  SELECT EXISTS (SELECT 1 FROM sie_imports WHERE company_id = :c AND job_state NOT IN ('completed', 'undone', 'failed'))
      OR EXISTS (SELECT 1 FROM fiscal_periods WHERE company_id = :c AND import_hold IS NOT NULL)
"""

_INCOMPLETE_IMPORTS = """
  SELECT
    (SELECT count(*) FROM sie_imports WHERE company_id = :c AND status IN ('pending', 'mapped'))
    + (SELECT count(*) FROM bank_file_imports WHERE company_id = :c AND status IN ('pending', 'processing'))
    + (SELECT count(*) FROM skattekonto_file_imports WHERE company_id = :c AND status IN ('pending', 'processing'))
"""

# Background writers that can run after the interactive company session has moved on.
_ACTIVE_AUTOMATIONS = """
  SELECT
    (SELECT count(*) FROM stripe_connections WHERE company_id = :c AND status IN ('pending', 'active'))
    + (SELECT count(*) FROM woocommerce_connections WHERE company_id = :c AND status IN ('pending', 'active'))
    + (SELECT count(*) FROM shopify_connections WHERE company_id = :c AND status IN ('pending', 'active'))
    + (SELECT count(*) FROM skatteverket_tokens WHERE company_id = :c AND status = 'active')
    + (SELECT count(*) FROM skatteverket_company_connections WHERE company_id = :c AND status IN ('pending', 'partial', 'verified'))
    + (SELECT count(*) FROM recurring_invoice_schedules WHERE company_id = :c AND status = 'active')
    + (SELECT count(*) FROM accrual_schedule_installments WHERE company_id = :c AND status = 'pending')
"""

_ZETTLE = "SELECT count(*) FROM zettle_connections WHERE company_id = :c AND status IN ('pending', 'active')"
_POS = "SELECT count(*) FROM pos_connections WHERE company_id = :c AND status <> 'disconnected'"

_BACKGROUND_WORK = """
  SELECT
    (SELECT count(*) FROM invoice_inbox_items WHERE company_id = :c AND status = 'processing')
    + (SELECT count(*) FROM receipts WHERE company_id = :c AND status IN ('pending', 'processing'))
    + (SELECT count(*) FROM operations WHERE company_id = :c AND status IN ('queued', 'running'))
    + (SELECT count(*) FROM pending_operations WHERE company_id = :c AND status = 'committing')
    + (SELECT count(*) FROM invoice_deliveries WHERE company_id = :c AND status IN ('preparing', 'pending'))
    + (SELECT count(*) FROM stripe_payouts WHERE company_id = :c AND status = 'processing')
    + (SELECT count(*) FROM stripe_payment_events WHERE company_id = :c AND status = 'processing')
    + (SELECT count(*) FROM whatsapp_conversations WHERE company_id = :c AND (pending_ack = true OR service_window_expires_at > now()))
    + (SELECT count(*) FROM whatsapp_messages message JOIN whatsapp_conversations conversation ON conversation.id = message.conversation_id
        WHERE conversation.company_id = :c AND message.processing_status IN ('received', 'processing'))
"""

# Known authority interactions as one conservative count. The final signature of a VAT declaration happens at
# Skatteverket and cannot be observed reliably, so a lock, a submit, a started VAT draft without a logged lock or
# submit, an AGI underlag awaiting signature (declaration row and extension cache are one workflow per period) and any
# ROT/RUT payout file all count as evidence.
_AUTHORITY_SUBMISSIONS = r"""
  SELECT
    (SELECT count(*) FROM agi_declarations
      WHERE company_id = :c AND (submitted_at IS NOT NULL OR status IN ('submitted', 'accepted', 'rejected')))
    + (SELECT count(*) FROM salary_runs WHERE company_id = :c AND agi_submitted_at IS NOT NULL)
    + (SELECT count(*) FROM arsredovisning_submissions
        WHERE company_id = :c AND environment = 'prod'
          AND (uploaded_at IS NOT NULL
               OR status IN ('sending', 'uploaded', 'unknown', 'inkommen', 'forelagd', 'komplettering', 'registrerad', 'avslutad')))
    + (SELECT count(*) FROM rot_rut_payout_requests
        WHERE company_id = :c AND (submitted_at IS NOT NULL OR status IN ('submitted', 'paid', 'partially_paid', 'rejected')))
    + (SELECT count(*) FROM skatteverket_api_audit_log
        WHERE company_id = :c AND outcome = 'ok' AND endpoint IN ('agi/submit', 'declaration/lock'))
    + (SELECT count(*) FROM skatteverket_api_audit_log WHERE company_id = :c AND outcome = 'ok' AND endpoint = 'declaration/submit')
    + (SELECT count(*) FROM extension_data state
        WHERE state.company_id = :c AND state.extension_id = 'skatteverket' AND state.key LIKE 'submission\_%' ESCAPE '\'
          AND NOT EXISTS (
            SELECT 1 FROM skatteverket_api_audit_log audit
             WHERE audit.company_id = :c AND audit.outcome = 'ok' AND audit.endpoint IN ('declaration/lock', 'declaration/submit')
               AND (audit.redovisningsperiod IS NULL OR audit.redovisningsperiod = substring(state.key FROM 12))))
    + (SELECT count(*) FROM (
        SELECT 'agi:' || CAST(declaration.period_year AS text) || lpad(CAST(declaration.period_month AS text), 2, '0') AS workflow
          FROM agi_declarations declaration
         WHERE declaration.company_id = :c AND declaration.status = 'pending_signature'
        UNION
        SELECT 'agi:' || regexp_replace(substring(state.key FROM char_length('agi_submission_') + 1), '[^0-9]', '', 'g') AS workflow
          FROM extension_data state
         WHERE state.company_id = :c AND state.extension_id = 'skatteverket' AND state.key LIKE 'agi\_submission\_%' ESCAPE '\'
           AND NOT EXISTS (
             SELECT 1 FROM agi_declarations declaration
              WHERE declaration.company_id = :c
                AND CAST(declaration.period_year AS text) || lpad(CAST(declaration.period_month AS text), 2, '0')
                    = regexp_replace(substring(state.key FROM char_length('agi_submission_') + 1), '[^0-9]', '', 'g')
                AND (declaration.submitted_at IS NOT NULL OR declaration.status IN ('submitted', 'accepted', 'rejected')))
        UNION
        SELECT 'rot_rut:' || CAST(request.id AS text) AS workflow
          FROM rot_rut_payout_requests request
         WHERE request.company_id = :c
           AND NOT (request.submitted_at IS NOT NULL OR request.status IN ('submitted', 'paid', 'partially_paid', 'rejected'))
      ) staging)
"""


async def _value(session: AsyncSession, sql: str, **params: Any) -> Any:
  return (await session.execute(text(sql), params)).scalar_one_or_none()


async def _run(session: AsyncSession, sql: str, **params: Any) -> int:
  return (await session.execute(text(sql), params)).rowcount  # type: ignore[attr-defined]


async def _lock(session: AsyncSession, tables: tuple[str, ...], company_id: UUID) -> None:
  for table in tables:
    await session.execute(text(f"SELECT 1 FROM {table} WHERE company_id = :c FOR UPDATE"), {"c": company_id})


def _trimmed(value: str | None) -> str:
  # SQL's trim(): spaces only.
  return (value or "").strip(" ")


def _refused(code: str) -> dict[str, Any]:
  return {"ok": False, "code": code}


async def company_migration_reset_snapshot(session: AsyncSession, company_id: UUID | str, *, support: bool = False) -> dict[str, Any]:
  """The fail-closed snapshot the preview and the locked reset share. Accounting records are retained data, reported as
  counts; archive, window, sandbox, lock, live bank, import, integration, worker and authority-filing state block.
  `support` lifts the window and lock blockers. The blockers come in the order the settings page lists them."""
  c = UUID(str(company_id))
  company = (
    (
      await session.execute(
        text("""
          SELECT co.archived_at IS NOT NULL AS archived,
                 co.created_at < now() - make_interval(days => :days) AS window_expired,
                 to_jsonb(co.created_at) AS created_at,
                 to_jsonb(co.created_at + make_interval(days => :days)) AS window_ends_at,
                 COALESCE(NULLIF(trim(cs.company_name), ''), NULLIF(trim(co.name), ''), CAST(co.id AS text)) AS display_name,
                 COALESCE(cs.is_sandbox, false) AS sandbox
            FROM companies co LEFT JOIN company_settings cs ON cs.company_id = co.id
           WHERE co.id = :c
        """),
        {"c": c, "days": WINDOW_DAYS},
      )
    )
    .mappings()
    .one_or_none()
  )
  if company is None:
    return {"eligible": False, "code": "COMPANY_RESET_NOT_FOUND", "blockers": [{"code": "company_not_found"}]}

  counts = dict((await session.execute(text(_COUNTS), {"c": c})).mappings().one())
  locked_periods = await _value(session, _LOCKED_PERIODS, c=c)
  live_bank_connections = await _value(session, _LIVE_BANK_CONNECTIONS, c=c)
  durable_import_running = await _value(session, _DURABLE_IMPORT_RUNNING, c=c)
  incomplete_imports = await _value(session, _INCOMPLETE_IMPORTS, c=c)
  automations = await _value(session, _ACTIVE_AUTOMATIONS, c=c)
  zettle = await _value(session, _ZETTLE, c=c)
  pos = await _value(session, _POS, c=c)
  background_work = await _value(session, _BACKGROUND_WORK, c=c)
  authority_submissions = await _value(session, _AUTHORITY_SUBMISSIONS, c=c)

  blockers: list[dict[str, Any]] = []

  def block(code: str, count: int) -> None:
    if count > 0:
      blockers.append({"code": code, "count": count})

  block("company_already_archived", int(company["archived"]))
  block("migration_window_expired", int(company["window_expired"] and not support))
  block("sandbox_company", int(company["sandbox"]))
  block("locked_or_closed_periods", 0 if support else locked_periods)
  block("live_bank_connections", live_bank_connections)
  block("imports_in_progress", 0 if durable_import_running else incomplete_imports)
  if automations > 0:
    block("active_integrations_or_schedules", automations + zettle + pos)
  block("background_work_in_progress", background_work)
  block("authority_submission_detected", authority_submissions)
  if automations == 0 and zettle > 0:
    block("active_integrations_or_schedules", zettle + pos)
  if durable_import_running:
    blockers.append({"code": "imports_in_progress"})
  if automations == 0 and zettle == 0:
    block("active_integrations_or_schedules", pos)

  return {
    "eligible": not blockers,
    "company_id": str(c),
    "display_name": company["display_name"],
    "created_at": company["created_at"],
    "window_ends_at": company["window_ends_at"],
    "counts": counts,
    "blockers": blockers,
    "support_override": support,
  }


async def _owner_refusal(session: AsyncSession, company_id: UUID, actor: UUID) -> dict[str, Any] | None:
  role = await _value(session, "SELECT role FROM company_members WHERE company_id = :c AND user_id = :u", c=company_id, u=actor)
  if role is None:
    return _refused("COMPANY_RESET_NOT_FOUND")
  return None if role == "owner" else _refused("COMPANY_RESET_FORBIDDEN")


async def get_company_migration_reset_eligibility(session: AsyncSession, company_id: UUID | str) -> dict[str, Any]:
  """`get_company_migration_reset_eligibility(p_company_id)`: the owner-only preview for the signed-in user
  (app.user_id), `{ok: true, eligibility}` or `{ok: false, code}`."""
  c = UUID(str(company_id))
  actor = await _value(session, "SELECT app.current_user_id()")
  if actor is None:
    return _refused("COMPANY_RESET_FORBIDDEN")
  refusal = await _owner_refusal(session, c, actor)
  return refusal or {"ok": True, "eligibility": await company_migration_reset_snapshot(session, c)}


async def reset_company_for_migration(
  session: AsyncSession, company_id: UUID | str, *, confirmed_name: str, reason: str, confirm_no_filed_declarations: bool, confirm_retained_archive: bool
) -> dict[str, Any]:
  """`reset_company_for_migration(...)` for the signed-in owner (app.user_id): archives the source company and creates
  its replacement atomically. `{ok: true, reset_id, source_company_id, replacement_company_id, archived_at, counts}` or
  `{ok: false, code, details}`; raises, with nothing written, when a statement is refused."""
  async with session.begin_nested():
    return await _reset(
      session,
      UUID(str(company_id)),
      confirmed_name,
      reason,
      confirmed=confirm_no_filed_declarations is True and confirm_retained_archive is True,
      support=False,
    )


async def support_reset_company_for_migration(
  session: AsyncSession, company_id: UUID | str, owner_user_id: UUID | str, *, confirmed_name: str, case_ref: str, support_actor: str, reason: str
) -> dict[str, Any]:
  """`support_reset_company_for_migration(...)`: support runs the reset as the company's owner, with the 90-day window
  and locked-period blockers lifted for that one company; every other blocker stands. The recorded reason names the
  case and who ran it. The reset's result with `support_case`, or `{ok: false, code}`."""
  case, supporter = _trimmed(case_ref), _trimmed(support_actor)
  if len(case) < 3 or len(supporter) < 2:
    return _refused("COMPANY_RESET_SUPPORT_CASE_REQUIRED")
  c, owner = UUID(str(company_id)), UUID(str(owner_user_id))
  if await _owner_refusal(session, c, owner) is not None:
    return _refused("COMPANY_RESET_FORBIDDEN")

  previous = current_db_context(session) or DBContext()
  await set_session_context(session, replace(previous, user_id=owner))
  try:
    async with session.begin_nested():
      result = await _reset(session, c, confirmed_name, f"Support ({case}, {supporter}): {_trimmed(reason)}", confirmed=True, support=True)
  finally:
    await set_session_context(session, previous)
  return {**result, "support_case": case}


async def _reset(session: AsyncSession, source_id: UUID, confirmed_name: str, reason: str, *, confirmed: bool, support: bool) -> dict[str, Any]:
  actor = await _value(session, "SELECT app.current_user_id()")
  if actor is None:
    return _refused("COMPANY_RESET_FORBIDDEN")

  # Outsiders and non-owners are rejected before any tenant-wide row lock; the same gate is repeated under lock below.
  if (refusal := await _owner_refusal(session, source_id, actor)) is not None:
    return refusal

  await _lock(session, ("zettle_connections",), source_id)
  # Serializes resets of the same source company.
  source = (await session.execute(text("SELECT * FROM companies WHERE id = :c FOR UPDATE"), {"c": source_id})).mappings().one_or_none()
  if source is None or source["archived_at"] is not None:
    return _refused("COMPANY_RESET_NOT_FOUND")

  await _lock(session, _LOCKED_BEFORE_WHATSAPP_MESSAGES, source_id)
  await session.execute(
    text("SELECT 1 FROM whatsapp_messages WHERE conversation_id IN (SELECT id FROM whatsapp_conversations WHERE company_id = :c) FOR UPDATE"),
    {"c": source_id},
  )
  await _lock(session, _LOCKED_AFTER_WHATSAPP_MESSAGES, source_id)
  await session.execute(text("SELECT 1 FROM user_preferences WHERE active_company_id = :c FOR UPDATE"), {"c": source_id})
  await _lock(session, _LOCKED_INTEGRATIONS, source_id)

  # A removed owner must not keep the authority the check before the locks gave them.
  if (refusal := await _owner_refusal(session, source_id, actor)) is not None:
    return refusal

  settings = (
    (await session.execute(text("SELECT company_name FROM company_settings WHERE company_id = :c FOR UPDATE"), {"c": source_id})).mappings().one_or_none()
  )
  display_name = _trimmed(settings["company_name"] if settings else None) or _trimmed(source["name"]) or str(source_id)
  if _trimmed(confirmed_name) != display_name:
    return _refused("COMPANY_RESET_CONFIRMATION_MISMATCH")
  if not 20 <= len(_trimmed(reason)) <= 1000:
    return _refused("COMPANY_RESET_REASON_INVALID")
  if not confirmed:
    return _refused("COMPANY_RESET_CONFIRMATION_REQUIRED")

  # Re-evaluated under the locks: no preview result is trusted for execution.
  eligibility = await company_migration_reset_snapshot(session, source_id, support=support)
  if not eligibility["eligible"]:
    return {**_refused("COMPANY_RESET_INELIGIBLE"), "details": eligibility}

  # The replacement keeps the source's team; a source without one gives it the owner's personal team. Read after every
  # check, so a refused reset makes no team.
  team_id = source["team_id"] or await ensure_user_team(session, actor)

  replacement_id, reset_id = uuid4(), uuid4()
  ids = {"source": source_id, "new": replacement_id}

  # now() is the transaction's, so every timestamp below is the same instant.
  await _run(session, "UPDATE companies SET archived_at = now(), archived_by = :u WHERE id = :source", source=source_id, u=actor)
  await _run(
    session,
    """
    INSERT INTO companies (id, name, org_number, entity_type, accounting_framework, created_by, team_id, tic_snapshot,
                           tic_snapshot_fetched_at, created_at, updated_at)
    SELECT :new, name, org_number, entity_type, accounting_framework, :u, :team, tic_snapshot, tic_snapshot_fetched_at, now(), now()
      FROM companies WHERE id = :source
    """,
    **ids,
    u=actor,
    team=team_id,
  )

  # The calling owner first: the membership guard then recognizes them while the other members are copied.
  for others in ("=", "<>"):
    await _run(
      session,
      f"""
      INSERT INTO company_members (company_id, user_id, role, source, invited_by, joined_at, created_at, updated_at)
      SELECT :new, user_id, role, source, invited_by, joined_at, now(), now()
        FROM company_members WHERE company_id = :source AND user_id {others} :u
      """,
      **ids,
      u=actor,
    )
  # A team the replacement joins here, and the source was never on, gives its members what it gives them in every
  # company of the team.
  if source["team_id"] is None:
    await sync_team_to_company(session, replacement_id, team_id)

  if settings is not None:
    # onboarding_complete and onboarding_step are copied: every answer onboarding collects is on this very row.
    await _run(
      session,
      """
      INSERT INTO company_settings
      SELECT (jsonb_populate_record(NULL::company_settings, to_jsonb(cs) || jsonb_build_object(
        'id', gen_random_uuid(), 'company_id', CAST(:new AS uuid), 'user_id', CAST(:u AS uuid), 'created_at', now(), 'updated_at', now(),
        'bookkeeping_locked_through', NULL, 'initial_setup_path', NULL, 'initial_setup_completed_at', NULL, 'initial_setup_dismissed_at', NULL
      ))).* FROM company_settings cs WHERE cs.company_id = :source
      """,
      **ids,
      u=actor,
    )

  # A fresh chart and a fresh voucher namespace: the source's voucher_sequences are deliberately not copied.
  await seed_chart_of_accounts(session, replacement_id, source["entity_type"])
  await _run(
    session,
    """
    INSERT INTO cash_accounts (company_id, ledger_account, currency, name, enabled, is_primary, source)
    VALUES (:new, '1930', 'SEK', 'Företagskonto (SEK)', true, true, 'manual')
    ON CONFLICT (company_id, ledger_account) DO NOTHING
    """,
    new=replacement_id,
  )

  # Inbound document routing follows the active company: the source's address replaces the one the insert provisioned.
  inboxes = await _value(session, "SELECT count(*) FROM company_inboxes WHERE company_id = :source AND status = 'active'", source=source_id)
  if inboxes > 0:
    await _run(session, "DELETE FROM company_inboxes WHERE company_id = :new AND status = 'active'", new=replacement_id)
    await _run(session, "UPDATE company_inboxes SET company_id = :new WHERE company_id = :source AND status = 'active'", **ids)
  inbound_domains = await _run(session, "UPDATE company_inbound_domains SET company_id = :new WHERE company_id = :source", **ids)
  # Counted here and moved after the reset row exists: the tenant guard on company_sending_domains lets a company_id
  # change through only for a recorded source and replacement.
  sending_domains = await _value(session, "SELECT count(*) FROM company_sending_domains WHERE company_id = :source", source=source_id)
  invitations = await _run(
    session, "UPDATE company_invitations SET company_id = :new WHERE company_id = :source AND status = 'pending' AND expires_at > now()", **ids
  )

  # Only the operational access needed to redo the migration. Accounting data and bank connections stay with the source.
  consents = await _run(session, "UPDATE provider_consents SET company_id = :new WHERE company_id = :source", **ids)
  await _run(session, "UPDATE company_subscriptions SET company_id = :new WHERE company_id = :source", **ids)
  await _run(session, "UPDATE company_capability_config SET company_id = :new WHERE company_id = :source", **ids)
  # The company insert seeded a new trial: removed before the original grants move, so a reset never extends one.
  await _run(session, "DELETE FROM capability_grants WHERE company_id = :new", new=replacement_id)
  await _run(session, "UPDATE capability_grants SET company_id = :new WHERE company_id = :source", **ids)
  await _run(session, "UPDATE user_preferences SET active_company_id = :new, updated_at = now() WHERE active_company_id = :source", **ids)

  await _run(
    session,
    """
    INSERT INTO company_migration_resets
      (id, source_company_id, replacement_company_id, actor_id, reason, confirmation_snapshot, source_counts, created_at)
    SELECT :id, co.id, :new, :u, :reason,
           jsonb_build_object('source_created_at', co.created_at) || CAST(:snapshot AS jsonb), CAST(:counts AS jsonb), now()
      FROM companies co WHERE co.id = :source
    """,
    **ids,
    id=reset_id,
    u=actor,
    reason=_trimmed(reason),
    snapshot=json.dumps(
      {
        "confirmed_name": _trimmed(confirmed_name),
        "confirmed_no_filed_declarations": True,
        "confirmed_retained_archive": True,
        "provider_consents_transferred": consents,
        "active_inboxes_transferred": inboxes,
        "inbound_domains_transferred": inbound_domains,
        "sending_domains_transferred": sending_domains,
        "pending_invitations_transferred": invitations,
      }
    ),
    counts=json.dumps(eligibility["counts"]),
  )
  await _run(session, "UPDATE company_sending_domains SET company_id = :new WHERE company_id = :source", **ids)

  await _run(
    session,
    """
    INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, new_state, description)
    VALUES
      (:u, :source, 'UPDATE', 'companies', :source, :u, jsonb_build_object('archived_at', NULL),
       jsonb_build_object('archived_at', now(), 'archived_by', CAST(:u AS uuid), 'replacement_company_id', CAST(:new AS uuid),
                          'migration_reset_id', CAST(:reset AS uuid)),
       'Source company archived for owner-confirmed migration reset'),
      (:u, :new, 'INSERT', 'companies', :new, :u, NULL,
       jsonb_build_object('source_company_id', CAST(:source AS uuid), 'migration_reset_id', CAST(:reset AS uuid)),
       'Replacement company created for owner-confirmed migration reset')
    """,
    **ids,
    u=actor,
    reset=reset_id,
  )

  return {
    "ok": True,
    "reset_id": str(reset_id),
    "source_company_id": str(source_id),
    "replacement_company_id": str(replacement_id),
    "archived_at": await _value(session, "SELECT to_jsonb(now())"),
    "counts": eligibility["counts"],
  }
