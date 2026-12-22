"""Article register routes (ports of src/app/api/articles/** and src/app/api/export/articles, parties.api.01):

  GET    /articles               the active company's articles (?include_inactive=1 adds deactivated ones)
  POST   /articles               create an article (auto-numbered when no number is given)
  GET    /articles/{id}          one article
  PATCH  /articles/{id}          sparse update (`active: false` is the soft delete)
  DELETE /articles/{id}          delete an article no invoice line references
  GET    /export/articles        the register as xlsx (default) or csv (?format=csv&include_inactive=1)
  GET    /currencies             the active currencies reference rows (ArticleForm's currency select; not an Accounted route)

Articles are master data, while invoice lines hold frozen copies of the accounting values. Accounted's
ensureInitialized() calls have no counterpart: event handlers register at import (PLAN 4.5).
"""

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.articles import commands
from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.api_schemas.invoices import CreateArticleSchema, UpdateArticleSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.events.bus import event_bus
from api.events.types import ArticleDeleted, event
from api.parties.exports import export_response, register_export
from api.parties.rows import attempt, json_rows, select_rows, sqlstate
from api.reports import service as xlsx
from api.sie import service as register

router = APIRouter(tags=["articles"])

ARTICLE_ID_PARAMS = {"article_id": "ARTICLE_NOT_FOUND"}


def _operation(ctx: RouteContext, log: Any) -> OperationContext:
  return OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=log)


@router.get("/articles", summary="List the company's articles", response_model=None)
@with_route_context("article.list")
async def list_articles(request: Request, ctx: RouteContext) -> Response:
  """{data: articles} by name (then id). `?include_inactive=1` returns soft-deactivated ones too (the archive view).
  Errors surface via the wrapper's canonical envelope."""
  include_inactive = request.query_params.get("include_inactive") == "1"
  filters: dict[str, Any] = {"company_id": ctx.company_id}
  if not include_inactive:
    filters["active"] = True
  result = await select_rows(ctx.session, "articles", filters, order="name ASC, id ASC")
  if result.error is not None:
    raise result.error
  return JSONResponse({"data": json_rows(result)})


@router.get("/currencies", summary="List the active currencies", response_model=None)
@with_route_context("currency.list")
async def list_currencies(ctx: RouteContext) -> Response:
  """{data: [{code, name}]} of the active rows of the currencies reference table, by sort_order. Accounted's
  ArticleForm read this from the browser with the Supabase client (`.from('currencies').select('code, name')
  .eq('active', true).order('sort_order')`); the web form has no database client here, so the same read is a route
  (parties.web.01, DECISIONS)."""
  result = await select_rows(ctx.session, "currencies", {"active": True}, columns="code, name", order="sort_order ASC")
  if result.error is not None:
    raise result.error
  return JSONResponse({"data": json_rows(result)})


@router.post("/articles", summary="Create an article", response_model=None)
@with_route_context("article.create", require_write=True)
async def create_article(request: Request, ctx: RouteContext) -> Response:
  log = ctx.log
  try:
    body = zod_output(await validate_body(request, CreateArticleSchema, log=log, operation="article.create"))
  except ValidationFailed as failed:
    return failed.response

  outcome = await commands.create_article(_operation(ctx, log), body)
  if not outcome.ok:
    return commands.article_refusal_response(outcome, log, ctx.request_id)
  return JSONResponse({"data": outcome.data})


@router.get("/articles/{article_id}", summary="Get one article", response_model=None)
@with_route_context("article.get", uuid_params=ARTICLE_ID_PARAMS)
async def get_article(ctx: RouteContext, article_id: str) -> Response:
  op_log = ctx.log.bind(articleId=article_id)
  result = await select_rows(ctx.session, "articles", {"id": article_id, "company_id": ctx.company_id})
  if result.error is not None:
    op_log.error("article fetch failed", error=str(result.error))
    return error_response_from_code("INTERNAL_ERROR", op_log, request_id=ctx.request_id, details={"reason": get_error_message(result.error)})
  if len(result.rows) != 1:
    # .single() on zero rows: PGRST116.
    return error_response_from_code("ARTICLE_NOT_FOUND", op_log, request_id=ctx.request_id)
  return JSONResponse({"data": json_rows(result)[0]})


@router.patch("/articles/{article_id}", summary="Update an article", response_model=None)
@with_route_context("article.update", require_write=True, uuid_params=ARTICLE_ID_PARAMS)
async def update_article(request: Request, ctx: RouteContext, article_id: str) -> Response:
  op_log = ctx.log.bind(articleId=article_id)
  try:
    body = zod_output(await validate_body(request, UpdateArticleSchema, log=op_log, operation="article.update"))
  except ValidationFailed as failed:
    return failed.response

  outcome = await commands.update_article(_operation(ctx, op_log), article_id, body)
  if not outcome.ok:
    return commands.article_refusal_response(outcome, op_log, ctx.request_id)
  return JSONResponse({"data": outcome.data})


@router.delete("/articles/{article_id}", summary="Delete an unused article", response_model=None)
@with_route_context("article.delete", require_write=True, uuid_params=ARTICLE_ID_PARAMS)
async def delete_article(ctx: RouteContext, article_id: str) -> Response:
  """An article may be deleted only while no invoice line references it; the preflight also covers drafts."""
  op_log = ctx.log.bind(articleId=article_id)

  found = await select_rows(ctx.session, "articles", {"id": article_id, "company_id": ctx.company_id}, columns="id")
  if found.error is not None:
    op_log.error("article lookup before delete failed", error=str(found.error))
    return error_response_from_code("ARTICLE_DELETE_FAILED", op_log, request_id=ctx.request_id, details={"reason": get_error_message(found.error)})
  if len(found.rows) != 1:
    return error_response_from_code("ARTICLE_NOT_FOUND", op_log, request_id=ctx.request_id)

  # invoice_items has no company_id column; tenancy is already enforced by the article lookup above.
  usage = await attempt(ctx.session, "SELECT count(*) AS n FROM invoice_items WHERE article_id = CAST(CAST(:a AS text) AS uuid)", {"a": article_id})
  if usage.error is not None:
    op_log.error("article usage check failed", error=str(usage.error))
    return error_response_from_code("ARTICLE_DELETE_FAILED", op_log, request_id=ctx.request_id, details={"reason": get_error_message(usage.error)})
  if int(usage.rows[0]["n"]) > 0:
    return error_response_from_code("ARTICLE_IN_USE", op_log, request_id=ctx.request_id)

  deleted = await attempt(
    ctx.session,
    "DELETE FROM articles WHERE id = CAST(CAST(:a AS text) AS uuid) AND company_id = :c RETURNING id",
    {"a": article_id, "c": ctx.company_id},
  )
  if deleted.error is not None:
    if sqlstate(deleted.error) == "23503":
      return error_response_from_code("ARTICLE_IN_USE", op_log, request_id=ctx.request_id)
    op_log.error("article delete failed", error=str(deleted.error))
    return error_response_from_code("ARTICLE_DELETE_FAILED", op_log, request_id=ctx.request_id, details={"reason": get_error_message(deleted.error)})
  if not deleted.rows:
    return error_response_from_code("ARTICLE_NOT_FOUND", op_log, request_id=ctx.request_id)

  await event_bus.emit(event(ArticleDeleted(article_id=article_id, company_id=str(ctx.company_id), user_id=str(ctx.user.id))), session=ctx.session)
  return JSONResponse({"success": True})


def article_export_row(a: dict[str, Any]) -> list[Any]:
  """One article as the export's cells, in the column order of ARTICLE_EXPORT_COLUMNS."""
  return [
    a.get("article_number"),
    a.get("name"),
    a.get("name_en"),
    a.get("type"),
    a.get("unit"),
    a.get("price_excl_vat"),
    a.get("currency"),
    a.get("vat_rate"),
    a.get("revenue_account"),
    a.get("cost_price"),
    a.get("ean"),
    a.get("housework_type"),
    a.get("notes"),
  ]


def article_export_columns() -> list[dict[str, Any]]:
  # Headers match the article importer's detector keywords so the file round-trips, including Valuta. Prices are
  # decimal (not the kr-suffixed currency format): articles can carry a non-SEK currency.
  return [
    xlsx.text_column("Artikelnummer"),
    xlsx.text_column("Benämning"),
    xlsx.text_column("Benämning (engelska)"),
    xlsx.text_column("Typ"),
    xlsx.text_column("Enhet"),
    xlsx.decimal_column("Försäljningspris"),
    xlsx.text_column("Valuta"),
    xlsx.integer_column("Moms %"),
    xlsx.text_column("Försäljningskonto"),
    xlsx.decimal_column("Inköpspris"),
    xlsx.text_column("EAN"),
    xlsx.text_column("ROT/RUT"),
    xlsx.text_column("Anteckning"),
  ]


@router.get("/export/articles", summary="Download the article register", response_model=None)
@with_route_context("article.export")
async def export_articles(request: Request, ctx: RouteContext) -> Response:
  """xlsx (default) or csv (?format=csv); ?include_inactive=1 adds deactivated articles. Read-only: viewers may
  export."""
  log = ctx.log
  fmt = register.parse_export_format(request.query_params.get("format"))
  include_inactive = request.query_params.get("include_inactive") == "1"
  try:
    filters: dict[str, Any] = {"company_id": ctx.company_id}
    if not include_inactive:
      filters["active"] = True
    articles = await select_rows(ctx.session, "articles", filters, order="name ASC, id ASC")
    if articles.error is not None:
      raise articles.error
    rows = json_rows(articles)
    built = await register_export(
      ctx,
      sheet={"name": "Artiklar", "columns": article_export_columns(), "rows": rows, "map_row": article_export_row},
      fmt=fmt,
      slug="artiklar",
    )
    # Audit trail: who exported what, when (sensitive bulk register download).
    log.info("register exported", entity="articles", format=fmt, rowCount=len(rows))
    return export_response(built)
  except Exception as err:
    log.error("article export failed", error=str(err))  # noqa: TRY400 (the TS's log.error, no traceback)
    return error_response(err, log, request_id=ctx.request_id)
