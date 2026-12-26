"""Refresh the Skatteverket-derived data right after a BankID consent (src/extensions/general/skatteverket/lib/post-connect-refresh.ts).

A personal token lives about 65 minutes, so right after the consent is the one reliable window for a fetch with it: the skattekonto
is synced, AGI payments settled and stuck pending-signature declarations have their kvittens re-checked. Best effort by contract:
every step catches its own failure, and none may fail the connect that just succeeded."""

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.common.logger import create_logger
from api.companies.capabilities import has_capability
from api.companies.entitlement_keys import CAPABILITY
from api.integrations.context_factory import create_extension_context
from api.skatteverket.agi_kvittens_reconcile import PendingAgiDeclaration, reconcile_agi_declaration
from api.skatteverket.auth_error import SkatteverketAuthError
from api.skatteverket.skattekonto_sync import sync_skattekonto
from api.skatteverket.token_store import RECONSENT_ERROR_CODES, keep_written, mark_needs_reconsent, usable_again

log = create_logger("skatteverket-post-connect")

MAX_KVITTENS_CHECKS = 12
"""A full year of monthly AGI periods, so a pathological backlog stays bounded."""


async def run_post_connect_refresh(session: AsyncSession, user_id: str, company_id: str) -> dict[str, bool | int]:
  """Answers `{synced, reconciled}`; never raises."""
  synced, reconciled = False, 0
  try:
    if not await has_capability(session, company_id, CAPABILITY.skatteverket):
      return {"synced": synced, "reconciled": reconciled}
  except Exception as err:
    log.warn("post-connect capability check failed", {"companyId": company_id, "message": str(err)})
    return {"synced": synced, "reconciled": reconciled}

  try:
    await sync_skattekonto(create_extension_context(session, user_id, company_id, "skatteverket"))
    await keep_written(session)
    synced = True
  except Exception as err:
    await usable_again(session)
    log.warn("post-connect skattekonto sync failed", {"companyId": company_id, "message": str(err)})
    # A terminal auth error straight after a consent means the granted token is unusable, in practice MISSING_SCOPE: a behörighet
    # was skipped on Skatteverket's page. The flag lets the panel ask for it.
    if isinstance(err, SkatteverketAuthError) and err.code in RECONSENT_ERROR_CODES:
      await mark_needs_reconsent(session, user_id, company_id, err.code, err.token_row.version if err.token_row else None)

  try:
    async with session.begin_nested():
      result = await session.execute(
        text("""
          SELECT id, company_id, salary_run_id, period_year, period_month FROM agi_declarations
          WHERE company_id = :c AND status = 'pending_signature' ORDER BY created_at LIMIT :n
        """),
        {"c": company_id, "n": MAX_KVITTENS_CHECKS},
      )
      pending = result.all()
  except DBAPIError as err:
    log.warn("post-connect kvittens lookup failed", {"companyId": company_id, "message": pg_error_message(err)})
    return {"synced": synced, "reconciled": reconciled}

  for row in pending:
    about = {"companyId": company_id, "declarationId": str(row.id)}
    run_id = str(row.salary_run_id) if row.salary_run_id else None
    declaration = PendingAgiDeclaration(str(row.id), str(row.company_id), run_id, row.period_year, row.period_month)
    try:
      outcome = await reconcile_agi_declaration(session, declaration, reconciled_by="post-connect", user_id=user_id)
    except Exception as err:
      await usable_again(session)
      log.warn("post-connect kvittens reconcile failed", {**about, "message": str(err)})
      continue
    if outcome.status == "signed":
      reconciled += 1
    elif outcome.status == "gateway_refused":
      # The gateway refuses the client itself (#2226): the same answer awaits every remaining period.
      log.warn("post-connect kvittens reconcile stopped: gateway refuses the APIGW client", {"companyId": company_id, "issue": "#2226"})
      break
    elif outcome.status == "error":
      log.warn("post-connect kvittens reconcile returned error", {**about, "message": outcome.error})
  return {"synced": synced, "reconciled": reconciled}
