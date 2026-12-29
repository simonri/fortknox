"""Article register import routes (ports of src/app/api/import/articles/{parse,match,execute}, import_export.api.01 and .17):

POST /import/articles/parse     read an Excel or CSV file and mark the articles the company already has
POST /import/articles/match     which rows of a file the browser read match an existing article
POST /import/articles/execute   import the confirmed rows
"""

from collections.abc import Sequence
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.api_schemas.periods import ArticleColumnOverridesSchema, ArticleImportExecuteSchema, ArticleImportMatchSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import safe_parse, zod_output
from api.sie.articles.execute import execute_article_import
from api.sie.articles.match import match_article_keys
from api.sie.articles.parser import parse_articles_file
from api.sie.articles.types import ParsedArticleRow
from api.sie.endpoints import router
from api.sie.shared.register_parse_route import RegisterParser, register_parse_response


def _validated_overrides(raw: Any) -> dict[str, Any] | None:
  parsed = safe_parse(ArticleColumnOverridesSchema, raw)
  return zod_output(parsed.data) if parsed.success else None


async def _annotated(ctx: RouteContext, rows: Sequence[ParsedArticleRow]) -> tuple[list[dict[str, Any]], int]:
  matches, duplicate_count = await match_article_keys(ctx.session, ctx.company_id, rows)
  return [{**row, "duplicate_match": match} for row, match in zip(rows, matches, strict=True)], duplicate_count


_ARTICLES = RegisterParser(register="article", parse=parse_articles_file, annotate=_annotated, validate_overrides=_validated_overrides)


@router.post("/import/articles/parse", summary="Parse an article register file", response_model=None)
@with_route_context("register_import.articles.parse")
async def parse_article_import(request: Request, ctx: RouteContext) -> Response:
  """Detects the columns (or takes `column_overrides`), reads the rows, and marks each that matches an existing article,
  by article number first and then by name. Writes nothing."""
  return await register_parse_response(request, ctx, _ARTICLES)


@router.post("/import/articles/match", summary="Match article keys against the register", response_model=None)
@with_route_context("register_import.articles.match")
async def match_article_import(request: Request, ctx: RouteContext) -> Response:
  """The article import reads its file in the browser (a supplier price list is larger than any request or response the host
  carries) and asks here which rows match an existing article: by article number, then by name, as the parse route annotates
  and the execute route matches. Takes the keys only, up to ARTICLE_MATCH_MAX_ROWS per call; answers one match or null per
  key, in order. Writes nothing."""
  try:
    body = zod_output(await validate_body(request, ArticleImportMatchSchema, log=ctx.log, operation="register_import.articles.match"))
  except ValidationFailed as failed:
    return failed.response
  try:
    matches, duplicate_count = await match_article_keys(ctx.session, ctx.company_id, body["rows"])
  except Exception as err:
    ctx.log.error("article import match failed", error=str(err), rowCount=len(body["rows"]))  # noqa: TRY400
    return error_response_from_code("REG_IMPORT_PARSE_FAILED", ctx.log, request_id=ctx.request_id, details={"reason": get_error_message(err)})
  return JSONResponse({"data": {"matches": matches, "duplicate_count": duplicate_count}})


@router.post("/import/articles/execute", summary="Import confirmed article rows", response_model=None)
@with_route_context("register_import.articles.execute", require_write=True)
async def execute_article_import_route(request: Request, ctx: RouteContext) -> Response:
  """Creates the new articles, and updates or skips the existing ones. A revenue account that is not an active class 1-3
  account is dropped with a warning; the chart of accounts is never changed."""
  try:
    body = zod_output(await validate_body(request, ArticleImportExecuteSchema, log=ctx.log, operation="register_import.articles.execute"))
  except ValidationFailed as failed:
    return failed.response
  rows, update_duplicates = body["rows"], body["update_duplicates"]
  log = ctx.log.bind(rowCount=len(rows), updateDuplicates=update_duplicates)
  try:
    async with ctx.session.begin_nested():
      operation = OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=log)
      result = await execute_article_import(operation, rows, update_duplicates=update_duplicates)
  except Exception as err:
    log.error("article import execute failed", error=str(err), errorClass=type(err).__name__)  # noqa: TRY400
    return error_response_from_code("REG_IMPORT_EXECUTE_FAILED", log, request_id=ctx.request_id, details={"reason": get_error_message(err)})
  log.info("article import complete", **{key: result[key] for key in ("created", "updated", "skipped", "failed")})
  return JSONResponse({"data": result})
