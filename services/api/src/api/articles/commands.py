"""Article create and update: the one write path behind POST /articles and PATCH /articles/{id} and the approval of an
agent's staged gnubok_create_article / gnubok_update_article (ports of src/lib/articles/article-commands.ts and
article-refusal-response.ts).

CreateArticleSchema and UpdateArticleSchema (api.common.api_schemas.invoices) are the one rule set; the input here is
their parsed output (`zod_output`), so a field nobody sent is absent.
"""

from typing import Any

from starlette.responses import Response

from api.agent import service as operations
from api.articles.service import check_revenue_account, ensure_article_number
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.service import AccountsNotInChartError, accounts_not_in_chart_response
from api.common.zod import js_trim
from api.events.bus import event_bus
from api.events.types import ArticleCreated, ArticleUpdated, event
from api.parties.rows import insert_returning, json_rows, select_rows, sqlstate, update_returning

UPDATE_FIELDS = (
  "name",
  "name_en",
  "type",
  "unit",
  "price_excl_vat",
  "vat_rate",
  "currency",
  "revenue_account",
  "cost_price",
  "ean",
  "housework_type",
  "notes",
  "article_number",
  "active",
)

# Optional texts a clear stores as null.
NULLABLE_TEXT = frozenset({"name_en", "ean", "notes", "article_number"})

ARTICLE_WRITE_FAILURES = ("ARTICLE_CREATE_FAILED", "ARTICLE_UPDATE_FAILED")


def _set_or_null(value: str | None) -> str | None:
  """An empty optional text field means "not set": stored as null, never as ''."""
  return (js_trim(value) or None) if isinstance(value, str) else None


async def _revenue_account_refusal(ctx: OperationContext, account: str | None) -> OperationOutcome | None:
  """The optional posting-account override against the company's chart. A class 1-3 account that is merely not
  activated answers ACCOUNTS_NOT_IN_CHART, so the dashboard offers activate-and-retry; anything else outside classes
  1-3 is ARTICLE_REVENUE_ACCOUNT_INVALID. None when the account may be pinned."""
  if not account:
    return None
  status = await check_revenue_account(ctx.session, ctx.company_id, account)
  if status == "activatable":
    return OperationOutcome(ok=False, code="ACCOUNTS_NOT_IN_CHART", details={"account_numbers": [account]})
  if status == "invalid":
    return OperationOutcome(ok=False, code="ARTICLE_REVENUE_ACCOUNT_INVALID")
  return None


def _article_row(body: dict[str, Any]) -> dict[str, Any]:
  """The row a validated create inserts, with the register's defaults."""

  def given(key: str, default: Any = None) -> Any:
    value = body.get(key)
    return default if value is None else value

  return {
    "name": body["name"],
    "name_en": _set_or_null(body.get("name_en")),
    "type": given("type", "tjanst"),
    "unit": given("unit", "st"),
    "price_excl_vat": body["price_excl_vat"],
    "vat_rate": given("vat_rate", 25),
    "currency": given("currency", "SEK"),
    "revenue_account": given("revenue_account"),
    "cost_price": given("cost_price"),
    "ean": _set_or_null(body.get("ean")),
    "housework_type": given("housework_type"),
    "notes": _set_or_null(body.get("notes")),
    "article_number": _set_or_null(body.get("article_number")),
  }


def _article_update_row(body: dict[str, Any]) -> dict[str, Any]:
  """The columns a validated update sets: only the fields sent."""
  return {key: _set_or_null(body[key]) if key in NULLABLE_TEXT else body[key] for key in UPDATE_FIELDS if key in body}


def _duplicate_number(article_number: str | None) -> OperationOutcome:
  return OperationOutcome(ok=False, code="ARTICLE_DUPLICATE_NUMBER", details={"articleNumber": article_number})


async def create_article(ctx: OperationContext, body: dict[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """Create one article. The dry run answers the row the create would insert (the article number is assigned on the
  real insert when none is given)."""
  refusal = await _revenue_account_refusal(ctx, body.get("revenue_account"))
  if refusal is not None:
    return refusal

  row = _article_row(body)
  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview=row)

  inserted = await insert_returning(ctx.session, "articles", {**row, "user_id": ctx.user_id, "company_id": ctx.company_id})
  if inserted.error is not None:
    if sqlstate(inserted.error) == "23505":
      return _duplicate_number(row["article_number"])
    ctx.log.error("article insert failed", error=str(inserted.error))
    return OperationOutcome(ok=False, code="ARTICLE_CREATE_FAILED", error=inserted.error)
  data = json_rows(inserted)[0]

  # Auto-number when the caller didn't supply one. Non-fatal: an unnumbered article is still usable and can be
  # numbered later.
  if not data.get("article_number"):
    try:
      data["article_number"] = await ensure_article_number(ctx.session, ctx.company_id, data["id"])
    except Exception as err:
      ctx.log.warning("article number assignment failed", error=str(err), articleId=data["id"])

  await event_bus.emit(event(ArticleCreated(article=data, company_id=str(ctx.company_id), user_id=str(ctx.user_id))), session=ctx.session)
  return OperationOutcome(ok=True, data=data, created=True)


async def update_article(ctx: OperationContext, article_id: str, body: dict[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """Update one article with the fields sent. The dry run answers the columns the update would set, after the same
  checks, beside the article as it is (`current`), so the approval card can show what each field held before."""
  refusal = await _revenue_account_refusal(ctx, body.get("revenue_account"))
  if refusal is not None:
    return refusal

  row = _article_update_row(body)
  key = {"id": article_id, "company_id": ctx.company_id}
  if dry_run:
    found = await select_rows(ctx.session, "articles", key, columns=", ".join(("id", *UPDATE_FIELDS)))
    if found.error is not None:
      ctx.log.error("article read failed", error=str(found.error))
      return OperationOutcome(ok=False, code="ARTICLE_UPDATE_FAILED", error=found.error)
    if not found.rows:
      return OperationOutcome(ok=False, code="ARTICLE_NOT_FOUND")
    existing = json_rows(found)[0]
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "article_id": article_id,
        "id": existing["id"],
        "name": existing["name"],
        "article_number": existing["article_number"],
        "current": {field: existing[field] for field in UPDATE_FIELDS},
        "changes": row,
      },
    )

  updated = await update_returning(ctx.session, "articles", row, key)
  if updated.error is not None:
    if sqlstate(updated.error) == "23505":
      return _duplicate_number(body.get("article_number"))
    ctx.log.error("article update failed", error=str(updated.error))
    return OperationOutcome(ok=False, code="ARTICLE_UPDATE_FAILED", error=updated.error)
  if not updated.rows:
    return OperationOutcome(ok=False, code="ARTICLE_NOT_FOUND")
  data = json_rows(updated)[0]

  await event_bus.emit(event(ArticleUpdated(article=data, company_id=str(ctx.company_id), user_id=str(ctx.user_id))), session=ctx.session)
  return OperationOutcome(ok=True, data=data)


def article_refusal_response(outcome: OperationOutcome, log: Any, request_id: str) -> Response:
  """A refusal as the dashboard response: ACCOUNTS_NOT_IN_CHART keeps the activate-and-retry envelope the article form
  reads, a write failure carries the database reason, and every other code is its structured error."""
  if outcome.code == "ACCOUNTS_NOT_IN_CHART":
    return accounts_not_in_chart_response(AccountsNotInChartError((outcome.details or {}).get("account_numbers") or []))
  return operations.session_failure_response(outcome, log, request_id, write_failure_codes=ARTICLE_WRITE_FAILURES)
