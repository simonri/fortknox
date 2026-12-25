"""Turns a pending_signature agi_declarations row into `submitted` once its kvittens exists
(src/extensions/general/skatteverket/lib/agi-kvittens-reconcile.ts).

The user signs the AGI on Skatteverket's Mina Sidor; the kvittens (uuidKvittens, signeradTid) is the canonical filing receipt.
Called from the kvittens cron and from the refresh right after a fresh BankID consent. `promote_agi_declaration` (the claim
and its side effects) is shared with the interactive check, so whichever path sees the kvittens first runs the side effects,
exactly once.

A SkatteverketAuthError propagates: the callers map it differently. One refusal is not about the connection and is an outcome
instead: GatewayRefused, Skatteverket's gateway rejecting the APIGW client itself. It is decided before any bearer is read, so
it is the same for every company behind that client, and a caller stops asking for the rest of its run."""

import json
import time
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.dates import js_date_parse
from api.bookkeeping.rows import pg_error_message
from api.common.logger import create_logger
from api.companies.org_number import company_redovisare
from api.deadlines.complete_tax_deadline import complete_tax_deadline
from api.mcp.service import skatteverket_connector_mode
from api.skatteverket.agi_client import AgiError, agi_get_kvittenser
from api.skatteverket.agi_kvittens_history import AgiKvittens, AgiKvittensRecorder, record_agi_kvittenser
from api.skatteverket.api_client import audit_user_id_for
from api.skatteverket.audit import SkvAuditActor
from api.skatteverket.auth_error import is_apigw_client_refusal
from api.skatteverket.format import format_redovisningsperiod
from api.skatteverket.kvittens_notification import KvittensNotification, send_kvittens_notification
from api.skatteverket.resolve_auth import NoReadAuth, resolve_user_read_auth
from api.skatteverket.token_store import keep_written, written

log = create_logger("agi-kvittens-reconcile")

type SkvGatewayRoute = Literal["direct", "connector"]
"""Which APIGW client a read goes out with: this installation's own, or the connector broker's. A refusal says something about
one client only, so callers key what they know by this."""

KVITTENS_NOTIFICATION_MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000
"""A kvittens signed longer ago than this is recorded without the mail: weeks later it is no confirmation any more."""


@dataclass(frozen=True, slots=True)
class PendingAgiDeclaration:
  id: str
  company_id: str
  salary_run_id: str | None
  period_year: int
  period_month: int

  @property
  def period(self) -> str:
    return format_redovisningsperiod("monthly", self.period_year, self.period_month)


@dataclass(frozen=True, slots=True)
class AgiOutcome:
  """'already_claimed': another run promoted the row first; no side effects ran.

  `error` is for the person who asked. For a refused read it is Skatteverket's own text, which for an enskild firma can carry
  the arbetsgivare's personnummer: a log takes `http_status` (set when the error is that refusal), never the text."""

  status: Literal["signed", "still_pending", "already_claimed", "no_token", "expired_token", "no_company_settings", "error"]
  error: str | None = None
  http_status: int | None = None
  kvittensnummer: str | None = None


@dataclass(frozen=True, slots=True)
class GatewayRefused:
  """`route` is the client that was, or would have been, refused; `asked` is False when the caller already knew."""

  route: SkvGatewayRoute
  asked: bool
  status: Literal["gateway_refused"] = "gateway_refused"
  error: None = None


def _signed_at_ms(kvittens: AgiKvittens) -> float | None:
  signed = kvittens.get("signeradTid")
  return js_date_parse(signed) if signed else None


def newest_agi_kvittens(kvittenser: Sequence[AgiKvittens] | None) -> AgiKvittens | None:
  """The latest signeradTid in a period's list, or the first listed when none carries one. The list holds every filing of the
  period, and nothing relies on the order Skatteverket returns it in."""
  newest: AgiKvittens | None = None
  newest_ms: float | None = None
  for kvittens in kvittenser or []:
    if not kvittens or not kvittens.get("uuidKvittens"):
      continue
    ms = _signed_at_ms(kvittens)
    if newest is None or (ms is not None and (newest_ms is None or ms > newest_ms)):
      newest, newest_ms = kvittens, ms
  return newest


async def declaration_kvittens(
  session: AsyncSession, company_id: str, salary_run_id: str | None, kvittenser: Sequence[AgiKvittens] | None
) -> AgiKvittens | AgiOutcome | None:
  """The kvittens the declaration may be promoted on, None while its own filing has none yet, or the error of a failed read.

  A correction gets its own kvittens, but the list also holds the earlier filing's. The candidate is the newest. When another
  run of the same payroll month is already filed (agi_submitted_at, from its own signeradTid), the candidate must be signed
  after that filing; otherwise the correction is not signed yet, and would show as filed with the original's kvittens."""
  newest = newest_agi_kvittens(kvittenser)
  if newest is None or not salary_run_id:
    return newest
  scope = {"c": company_id, "run": salary_run_id}
  try:
    async with session.begin_nested():
      result = await session.execute(text("SELECT period_year, period_month FROM salary_runs WHERE id = :run AND company_id = :c"), scope)
      run = result.first()
  except DBAPIError as e:
    return AgiOutcome("error", f"Kunde inte läsa lönekörningen: {pg_error_message(e)}")
  if run is None:
    return newest
  try:
    async with session.begin_nested():
      result = await session.execute(
        text("""
          SELECT max(agi_submitted_at) FROM salary_runs
          WHERE company_id = :c AND period_year = :y AND period_month = :m AND id <> :run AND agi_submitted_at IS NOT NULL
        """),
        {**scope, "y": run.period_year, "m": run.period_month},
      )
      earlier_filing = result.scalar_one()
  except DBAPIError as e:
    return AgiOutcome("error", f"Kunde inte läsa månadens tidigare inlämningar: {pg_error_message(e)}")
  if earlier_filing is None:
    return newest
  signed = _signed_at_ms(newest)
  return newest if signed is not None and signed > earlier_filing.timestamp() * 1000 else None


async def reconcile_agi_declaration(
  session: AsyncSession,
  decl: PendingAgiDeclaration,
  *,
  reconciled_by: Literal["cron", "post-connect"],
  user_id: str | None = None,
  refused_routes: Collection[SkvGatewayRoute] = (),
) -> AgiOutcome | GatewayRefused:
  """`refused_routes`: the routes the caller has already seen refused in this run, not asked again."""
  company_id = decl.company_id
  # Always a member's own token, never the platform's ombud credentials: the AGI hantera API needs "Registreringsombud
  # arbetsgivardeklaration", a role we do not ask for.
  resolved = await resolve_user_read_auth(session, company_id, user_id=user_id)
  if isinstance(resolved, NoReadAuth):
    # A connection flagged needs_reconsent cannot heal on its own: skipped, not failed every run.
    return AgiOutcome("expired_token", "needs_reconsent") if resolved.reason == "needs_reconsent" else AgiOutcome("no_token")

  arbetsgivare = await company_redovisare(session, company_id)
  if not arbetsgivare:
    return AgiOutcome("no_company_settings")

  # From the credential actually resolved, so the caller's breaker never disagrees with the request about the route.
  route: SkvGatewayRoute = "connector" if resolved.auth.mode == "user" and skatteverket_connector_mode(company_id) else "direct"
  if route in refused_routes:
    return GatewayRefused(route, asked=False)

  actor = SkvAuditActor(company_id, user_id or audit_user_id_for(resolved.auth))
  try:
    answer = await agi_get_kvittenser(session, resolved.auth, arbetsgivare, decl.period, actor)
  except Exception as err:
    if is_apigw_client_refusal(err):
      return GatewayRefused(route, asked=True)
    raise
  if isinstance(answer, AgiError):
    return AgiOutcome("error", answer.error, http_status=answer.status)

  # Every receipt is kept before the declaration moves on. A failed write leaves it pending, so the next run records and
  # promotes together.
  kvittenser = answer.data.get("kvittenser")
  not_recorded = await record_agi_kvittenser(session, company_id, decl.period_year, decl.period_month, kvittenser, reconciled_by)
  if not_recorded is not None:
    return AgiOutcome("error", f"Kunde inte spara kvittensen: {not_recorded}")

  kvittens = await declaration_kvittens(session, company_id, decl.salary_run_id, kvittenser)
  if isinstance(kvittens, AgiOutcome):
    return kvittens
  if kvittens is None:
    return AgiOutcome("still_pending")
  return await promote_agi_declaration(
    session, decl, kvittens, reconciled_by=reconciled_by, submitted_by=resolved.token_user_id, notify_user_id=resolved.token_user_id
  )


async def promote_agi_declaration(
  session: AsyncSession,
  decl: PendingAgiDeclaration,
  kvittens: AgiKvittens,
  *,
  reconciled_by: AgiKvittensRecorder,
  submitted_by: str | None,
  notify_user_id: str | None,
  from_statuses: Sequence[str] = ("pending_signature",),
) -> AgiOutcome:
  """Promote a declaration to `submitted` from a kvittens and run the filing's side effects (salary run stamp, cache cleanup,
  deadline, mail) exactly once.

  `notify_user_id` None sends no mail: the interactive check shows the receipt itself. `from_statuses`: the statuses the claim
  may promote from; the interactive check also takes a declaration filed by hand at Skatteverket. A row that already carries
  a receipt is never claimed again."""
  context = {"declarationId": decl.id, "companyId": decl.company_id, "period": decl.period}
  kvittensnummer = kvittens.get("uuidKvittens")
  if not kvittensnummer:
    return AgiOutcome("error", "Kvittensen saknar kvittensnummer.")

  # uuidKvittens confirms Skatteverket accepted the AGI. Without signeradTid the time of this reconciliation is recorded, an
  # upper bound marked submittedAtEstimated: NULL would hide that the filing happened (BFNAR 2013:2 kap 8, BFL 5 kap 6 §).
  signerad_tid = kvittens.get("signeradTid")
  submitted_at = signerad_tid or datetime.now(UTC).isoformat()
  if not signerad_tid:
    log.warn("kvittens missing signeradTid; using reconciliation time", context)

  # submitted_by is the technical submitter, who connected via BankID. The legal signatory is response_data.signeradAv.
  response_data = {
    **{key: kvittens.get(key) for key in ("signeradAv", "signeradTid", "arbetsgivare", "period", "underlag")},
    "submittedAtEstimated": not signerad_tid,
    "uuidKvittens": kvittensnummer,
    "reconciledBy": reconciled_by,
  }

  async def claim() -> bool:
    """The cron, the refresh and the panel's check can race: no updated row means another won."""
    result = await session.execute(
      text("""
        UPDATE agi_declarations SET status = 'submitted', kvittensnummer = :number, submitted_at = CAST(CAST(:at AS text) AS timestamptz),
          submitted_by = :by, response_data = CAST(:data AS jsonb)
        WHERE id = :id AND company_id = :c AND status = ANY(CAST(:statuses AS text[])) RETURNING id
      """),
      {
        "number": kvittensnummer,
        "at": submitted_at,
        "by": submitted_by,
        "data": json.dumps(response_data),
        "id": decl.id,
        "c": decl.company_id,
        "statuses": list(from_statuses),
      },
    )
    return result.first() is not None

  try:
    claimed = await written(session, claim)
  except DBAPIError as e:
    return AgiOutcome("error", f"Kunde inte uppdatera deklarationen: {pg_error_message(e)}")
  if not claimed:
    return AgiOutcome("already_claimed")

  if decl.salary_run_id:

    async def stamp_run() -> None:
      await session.execute(
        text("UPDATE salary_runs SET agi_submitted_at = CAST(CAST(:at AS text) AS timestamptz) WHERE id = :run AND company_id = :c"),
        {"at": submitted_at, "run": decl.salary_run_id, "c": decl.company_id},
      )

    try:
      await written(session, stamp_run)
    except DBAPIError as e:
      # No run revisits a submitted declaration, so the stamp stays missing until someone sets it: an error.
      log.error("salary_runs agi_submitted_at stamp failed after claim", {**context, "message": pg_error_message(e)})  # noqa: TRY400 - the TS log.error

  # The cached submission state, or the panel shows a stale "awaiting signature" view. Keyed by period, one declaration each.
  async def clear_cached_state() -> None:
    await session.execute(
      text("DELETE FROM extension_data WHERE company_id = :c AND extension_id = 'skatteverket' AND key = :k"),
      {"c": decl.company_id, "k": f"agi_submission_{decl.period}"},
    )

  try:
    await written(session, clear_cached_state)
  except DBAPIError:
    pass

  # The filing is recorded: from here on every step is best effort, and one that fails skips none of the others.
  try:
    await complete_tax_deadline(session, decl.company_id, ["arbetsgivardeklaration"], f"{decl.period_year}-{decl.period_month:02d}", "confirmed")
    await keep_written(session)
  except Exception as err:
    # Never retried (the declaration is submitted now): an error.
    log.error("completeTaxDeadline failed after successful filing", {**context, "message": str(err)})  # noqa: TRY400 - the TS log.error

  signed_ms = _signed_at_ms(kvittens)
  stale = signed_ms is not None and time.time() * 1000 - signed_ms > KVITTENS_NOTIFICATION_MAX_AGE_MS
  if stale:
    log.info("kvittens observed long after signing; recorded without notification", context)
  if notify_user_id and not stale:
    notification = KvittensNotification(decl.company_id, notify_user_id, "agi", decl.period, kvittensnummer, decl.id)
    try:
      await send_kvittens_notification(session, notification)
    except Exception as err:
      log.warn("sendKvittensNotification failed after successful filing", {**context, "message": str(err)})

  return AgiOutcome("signed", kvittensnummer=kvittensnummer)
