"""The text an invoice line takes from an article (port of src/lib/articles/line-name.ts, crm#1084)."""

from collections.abc import Mapping, Sequence
from typing import Any, Literal, TypedDict

from api.common.zod import js_trim

# The language a customer-facing document is written in: the invoice PDF and email follow customers.language, so an
# article line follows it too.
type DocumentLanguage = Literal["sv", "en"]


def document_language_of(customer: Mapping[str, Any] | None) -> DocumentLanguage:
  return "en" if customer is not None and customer.get("language") == "en" else "sv"


def article_line_name(article: Mapping[str, Any], language: DocumentLanguage) -> str:
  """The English benämning on an English-language document when the article has one, the Swedish name otherwise. The one
  rule every door that fills a line from an article uses: the invoice editor, the kundorder form and the agent's
  create/update invoice and create sales order tools."""
  english = js_trim(article.get("name_en") or "")
  return english if language == "en" and english else article["name"]


class ArticleNameSwap(TypedDict):
  index: int
  description: str


def plan_article_name_swap(
  *, items: Sequence[Mapping[str, Any] | None], articles: Sequence[Mapping[str, Any]], from_: DocumentLanguage, to: DocumentLanguage
) -> list[ArticleNameSwap]:
  """A draft whose language changes (another customer is picked) moves its article lines to the new language, but only
  the lines whose text is still exactly what the article gave them in the old one: a text the user typed or edited stays
  as it is. Lines whose article has no English name, or that are no longer linked to an article, have nothing to switch
  to."""
  if from_ == to:
    return []
  by_id = {article["id"]: article for article in articles}
  swaps: list[ArticleNameSwap] = []
  for index, item in enumerate(items):
    if not item or not item.get("article_id") or item.get("line_type") == "text":
      continue
    article = by_id.get(item["article_id"])
    if article is None:
      continue
    previous, following = article_line_name(article, from_), article_line_name(article, to)
    if previous != following and (item.get("description") or "") == previous:
      swaps.append({"index": index, "description": following})
  return swaps
