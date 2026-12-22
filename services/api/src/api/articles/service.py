"""Article services (src/lib/articles): article numbering (the generate_article_number RPC) and the posting-account
guard on the per-article revenue account override.

The register's sort and currency-scope helpers are browser-only and live in apps/web/src/lib/articles.
"""

from typing import Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_reference import get_bas_reference
from api.accounts.ops import attempt
from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.common.db import current_db_context
from api.parties.rpc import RpcError

type RevenueAccountStatus = Literal["ok", "activatable", "invalid"]


async def _claim_article_number(session: AsyncSession, company_id: UUID | str, article_id: UUID | str, number: str) -> bool:
  """Give the article `number` unless another article of the company has it."""
  params = {"n": number, "a": str(article_id), "c": str(company_id)}
  taken = await session.execute(text("SELECT 1 FROM articles WHERE company_id = CAST(:c AS uuid) AND article_number = :n"), params)
  if taken.first() is not None:
    return False
  try:
    async with session.begin_nested():
      await session.execute(text("UPDATE articles SET article_number = :n WHERE id = CAST(:a AS uuid) AND company_id = CAST(:c AS uuid)"), params)
  except IntegrityError as e:
    if pg_error_code(e) != "23505":
      raise
    return False
  return True


async def generate_article_number(session: AsyncSession, company_id: UUID | str, article_id: UUID | str) -> str:
  """`generate_article_number(p_company_id, p_article_id)`: the article's number, assigned from
  company_settings.next_article_number when it has none. Idempotent (a numbered article keeps its number without
  consuming one) and race-safe: the article row and the counter are locked, so two callers on the same article both get
  the same number. Numbers already taken in the company (typed by hand or imported) are skipped.
  The caller must be a member of the company (42501); a session without an
  acting user is the trusted service path."""
  try:
    async with session.begin_nested():
      ctx = current_db_context(session)
      if ctx is not None and ctx.user_id is not None:
        member = (
          await session.execute(
            text("SELECT 1 FROM company_members WHERE user_id = :u AND company_id = CAST(:c AS uuid)"), {"u": ctx.user_id, "c": str(company_id)}
          )
        ).scalar_one_or_none()
        if member is None:
          raise RpcError(f"unauthorized: caller is not a member of company {company_id}", "42501")

      found = (
        await session.execute(
          text("SELECT article_number FROM articles WHERE id = CAST(:a AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE"),
          {"a": str(article_id), "c": str(company_id)},
        )
      ).first()
      if found is None:
        raise RpcError(f"Article {article_id} not found in company {company_id}")
      if found.article_number is not None:
        return found.article_number

      # Lock the counter row: concurrent callers in the same company serialize here.
      number = (
        await session.execute(text("SELECT next_article_number FROM company_settings WHERE company_id = CAST(:c AS uuid) FOR UPDATE"), {"c": str(company_id)})
      ).scalar_one_or_none()
      if number is None:
        raise RpcError(f"Company settings not found for company {company_id}")

      # Walk to the first number not taken in this company. The unique index still guards the write: a manual insert of
      # the same number that lands between the check and the UPDATE only rolls back the savepoint, and the walk moves on.
      while not await _claim_article_number(session, company_id, article_id, str(number)):
        number += 1

      await session.execute(
        text("UPDATE company_settings SET next_article_number = :n, updated_at = now() WHERE company_id = CAST(:c AS uuid)"),
        {"n": number + 1, "c": str(company_id)},
      )
      return str(number)
  except DBAPIError as e:
    raise RpcError(pg_error_message(e), pg_error_code(e) or "P0001") from e


async def ensure_article_number(session: AsyncSession, company_id: UUID | str, article_id: UUID | str) -> str:
  """Assign an article number via generate_article_number (lib/articles/ensure-article-number.ts). Unlike invoice
  numbers, article numbers are master data with no BFL sequence obligation, so a gap is harmless."""
  try:
    data = await generate_article_number(session, company_id, article_id)
  except RpcError as e:
    raise RuntimeError(f"Failed to assign article number: {e.message}") from e
  if not data:
    raise RuntimeError("Failed to assign article number: no value returned")
  return data


async def check_revenue_account(session: AsyncSession, company_id: UUID | str, account: str) -> RevenueAccountStatus:
  """Classify a per-article invoice posting-account override against the company's chart
  (lib/articles/validate-revenue-account.ts checkRevenueAccount):

  - 'ok': an active class 1-3 account in the chart;
  - 'activatable': a class 1-3 account that is merely missing or inactive (an inactive chart row, or a known BAS
    class 1-3 number not in the chart yet); routes answer ACCOUNTS_NOT_IN_CHART so activate-and-retry applies;
  - 'invalid': anything else, never bookable.

  Raises on an unexpected database error so the route wrapper maps it to the canonical envelope."""
  result = await attempt(
    session,
    "SELECT account_class, is_active FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid) AND account_number = :n",
    {"c": str(company_id), "n": account},
  )
  if result.error is not None:
    raise result.error
  # .maybeSingle(): more than one row is PostgREST's error (account_number is unique per company, so never here).
  data = result.first
  if data is not None:
    if data["account_class"] < 1 or data["account_class"] > 3:
      return "invalid"
    return "ok" if data["is_active"] else "activatable"

  ref = get_bas_reference(account)
  return "activatable" if ref and 1 <= ref["account_class"] <= 3 else "invalid"
