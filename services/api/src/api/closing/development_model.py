"""The company's model for internally generated intangible assets under K3 (BFNAR 2012:1 punkt 18.7): the
kostnadsföringsmodell ('expense') or the aktiveringsmodell ('capitalise'), applied consistently to every such asset
(src/lib/bokslut/assets/development-model.ts and the RPC it writes through). Stored on
companies.development_expenditure_model; the K3 accounting policies note reads it."""

from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.actor_context import get_actor
from api.bookkeeping.journal_rpc import RpcError, as_rpc_error, context_user
from api.closing import repository
from api.common.db import ActorType, DBContext, current_db_context, set_session_context
from api.common.zod import ZodModel
from api.companies.accounting_framework import list_fiscal_year_frameworks
from api.companies.permissions import user_is_company_admin

DEVELOPMENT_MODELS: tuple[str, ...] = ("expense", "capitalise")
type DevelopmentModel = Literal["expense", "capitalise"]


class DevelopmentModelSchema(ZodModel):
  development_expenditure_model: Literal["expense", "capitalise"]


_NOT_K3 = "Modellen för internt upparbetade immateriella tillgångar väljs bara enligt K3 (punkt 18.7); enligt K2 kostnadsförs eget utvecklingsarbete alltid."
_CAPITALISED = "Aktiverat eget utvecklingsarbete finns i anläggningsregistret. Ett byte till kostnadsföringsmodellen är ett byte av redovisningsprincip (K3 kap. 10) och görs inte här."  # noqa: E501


class DevelopmentModelRefusedError(Exception):
  """Why the model cannot be set: not a K3 company, or own development is on the books."""

  code = "DEVELOPMENT_MODEL_REFUSED"

  def __init__(self, reason: Literal["not_k3", "capitalised_assets"]) -> None:
    super().__init__(_NOT_K3 if reason == "not_k3" else _CAPITALISED)
    self.reason = reason


async def get_development_model(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  """{model, framework}: the model, and whether the company reports under K3 for it. The model is a policy for the K3
  years, so K3 when an open year (not closed, not locked) is reported under K3, an elected next year included; with no
  fiscal year yet, the company setting. Not companies.accounting_framework alone: that is the latest year's.
  set_development_expenditure_model judges the same way."""
  try:
    default, model = await repository.development_policy(session, company_id)
  except SQLAlchemyError as error:
    raise RuntimeError(f"Kunde inte läsa redovisningsprinciperna: {error}") from error
  years = await list_fiscal_year_frameworks(session, company_id)
  k3 = any(not year["is_closed"] and not year["locked_at"] and year["framework"] == "k3" for year in years) if years else default == "k3"
  return {"model": model if model in DEVELOPMENT_MODELS else None, "framework": "k3" if k3 else "k2"}


async def set_development_model(
  session: AsyncSession, company_id: UUID, model: DevelopmentModel, *, dry_run: bool = False, user_id: UUID | None = None
) -> DevelopmentModel:
  """Set the model. K3 companies only; a switch to the kostnadsföringsmodell is refused while capitalised own development
  is on the register, since that is a change of accounting policy with restated comparatives (K3 kap. 10), not a setting.
  `dry_run` makes the same checks and writes nothing. `user_id` names the person for a door without a signed-in user (API
  key, MCP); the surrounding actor scope names the credential."""
  current = await get_development_model(session, company_id)
  if current["framework"] != "k3":
    raise DevelopmentModelRefusedError("not_k3")
  if model == "expense" and current["model"] == "capitalise":
    try:
      capitalised = await repository.holds_own_development(session, company_id)
    except SQLAlchemyError as error:
      raise RuntimeError(f"Kunde inte läsa anläggningsregistret: {error}") from error
    if capitalised:
      raise DevelopmentModelRefusedError("capitalised_assets")
  if dry_run or current["model"] == model:
    return model
  actor = get_actor()
  try:
    await set_development_expenditure_model(session, company_id, model, user_id, actor.type if actor else None, actor.label if actor else None)
  except RpcError as error:
    if error.message == "DEVELOPMENT_MODEL_REFUSED":
      raise DevelopmentModelRefusedError("not_k3") from None
    raise RuntimeError(f"Kunde inte spara redovisningsprincipen: {error.message}") from error
  return model


# The model is chosen when an open year is reported under K3; with no fiscal year yet, the company setting decides.
_REPORTS_UNDER_K3 = text("""
  SELECT CASE WHEN EXISTS (SELECT 1 FROM fiscal_periods WHERE company_id = :c)
           THEN EXISTS (
             SELECT 1 FROM fiscal_periods p
              WHERE p.company_id = :c AND NOT p.is_closed AND p.locked_at IS NULL AND public.fiscal_year_framework(:c, p.id) = 'k3'
           )
           ELSE coalesce(public.fiscal_year_framework(:c, NULL) = 'k3', false)
         END
""")


@as_rpc_error
async def set_development_expenditure_model(
  session: AsyncSession,
  company_id: UUID,
  model: str,
  user_id: UUID | None = None,
  actor_type: ActorType | None = None,
  actor_label: str | None = None,
) -> str:
  """The `set_development_expenditure_model(p_company_id, p_model, p_user_id, p_actor_type, p_actor_label)` RPC
  (20261031200701_development_expenditure_model): set companies.development_expenditure_model and answer it. A signed-in
  caller must be an owner or admin of the company and is always the user recorded; a door without one names the acting
  user, actor type and label. The kept audit_development_expenditure_model trigger records them from the database context
  (behandlingshistorik, BFL 5 kap. 11 §, BFNAR 2013:2 punkt 9.16).

  Refusals as RpcError: 42501 not an owner or admin, 22023 an unknown model, P0002 no such company, PT409
  DEVELOPMENT_MODEL_REFUSED without an open K3 year."""
  signed_in = await context_user(session)
  if signed_in is not None and not await user_is_company_admin(session, company_id, signed_in):
    raise RpcError(f"unauthorized accounting policy change for company {company_id}", "42501")
  if model not in DEVELOPMENT_MODELS:
    raise RpcError(f"Invalid development expenditure model {'<NULL>' if model is None else model}", "22023")

  company = {"c": company_id}
  if (await session.execute(text("SELECT 1 FROM companies WHERE id = :c FOR UPDATE"), company)).one_or_none() is None:
    raise RpcError(f"Company not found: {company_id}", "P0002")
  if not (await session.execute(_REPORTS_UNDER_K3, company)).scalar_one():
    raise RpcError("DEVELOPMENT_MODEL_REFUSED", "PT409", hint="The K3 18.7 model is chosen only under K3.")

  previous = current_db_context(session) or DBContext()
  await set_session_context(
    session, DBContext(user_id=signed_in or user_id, company_id=previous.company_id or company_id, actor_type=actor_type, actor_label=actor_label)
  )
  try:
    # A savepoint: after a refusal the transaction still takes the previous context back.
    async with session.begin_nested():
      await session.execute(text("UPDATE companies SET development_expenditure_model = :model WHERE id = :c"), {**company, "model": model})
  finally:
    await set_session_context(session, previous)
  return model
