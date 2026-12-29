"""Matching file rows to the company's articles (port of src/lib/import/articles/match.ts): by article number first, then
by name (trimmed, any case). The review step and the execute step match the same way, so what the review calls an existing
article is what the import then skips or updates."""

from collections.abc import Callable, Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.parties.rows import json_rows, select_rows
from api.sie.articles.types import ArticleDuplicateMatch
from api.sie.shared.column_utils import normalize_name_key

type ArticleMatcher = Callable[[Mapping[str, Any]], ArticleDuplicateMatch | None]


async def load_article_keys(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """Every article of the company as {id, name, article_number}."""
  found = await select_rows(session, "articles", {"company_id": company_id}, columns="id, name, article_number", order="id")
  if found.error is not None:
    raise found.error
  return json_rows(found)


async def load_article_matcher(session: AsyncSession, company_id: UUID) -> ArticleMatcher:
  by_number: dict[str, dict[str, Any]] = {}
  by_name: dict[str, dict[str, Any]] = {}
  for article in await load_article_keys(session, company_id):
    if article["article_number"]:
      by_number[article["article_number"]] = article
    if key := normalize_name_key(article["name"]):
      by_name.setdefault(key, article)

  def match(row: Mapping[str, Any]) -> ArticleDuplicateMatch | None:
    if row["article_number"] and (found := by_number.get(row["article_number"])):
      return {"article_id": found["id"], "matched_by": "article_number", "existing_name": found["name"]}
    key = normalize_name_key(row["name"])
    if key and (found := by_name.get(key)):
      return {"article_id": found["id"], "matched_by": "name", "existing_name": found["name"]}
    return None

  return match


async def match_article_keys(session: AsyncSession, company_id: UUID, keys: Sequence[Mapping[str, Any]]) -> tuple[list[ArticleDuplicateMatch | None], int]:
  """matchArticleKeys: each key's match, in order, and how many matched."""
  match = await load_article_matcher(session, company_id)
  matches = [match(key) for key in keys]
  return matches, sum(m is not None for m in matches)
