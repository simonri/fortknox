"""Search over the purchase categories for the picker ("Vad köptes?"; port of src/lib/categories/purchase-category-search.ts):
a person types part of a name and the list narrows to what matches. Pure: the names come in already translated (the
reader's locale), so this module holds no messages.

Matching folds case, diacritics and punctuation ("tag" finds "Tåg", "it support" finds "IT-support"), and every typed word
has to match somewhere: the category's name, its group's name, or the start of a word in its line keywords
(purchase_category_keywords). The keywords are Swedish and English, so either language finds a category in both locales
("chair" finds Kontorsmöbler, "stol" finds Office furniture).

Ranking, best first: a word of the name starting with what was typed, the name containing it, the group's name containing
it, a keyword starting with it. Several typed words add up; a tie keeps display order.
"""

import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from api.supplier_invoices.purchase_categories import PURCHASE_CATEGORIES, PURCHASE_CATEGORY_CODES, PurchaseCategoryCode, PurchaseCategoryGroup
from api.supplier_invoices.purchase_category_keywords import PURCHASE_CATEGORY_KEYWORDS


def fold_search_text(raw: str) -> str:
  """Lower case, diacritics and punctuation dropped, single spaces: what search compares."""
  bare = "".join(ch for ch in unicodedata.normalize("NFD", raw) if unicodedata.category(ch)[0] != "M").lower()
  return " ".join("".join(ch if unicodedata.category(ch)[0] in "LN" else " " for ch in bare).split())


@dataclass(frozen=True, slots=True)
class PurchaseCategorySearchEntry:
  """One category as search reads it, folded once so a keystroke is substring checks only."""

  code: PurchaseCategoryCode
  name: str  # Folded, with a leading space so a word start reads as ' ' + the word.
  group_name: str  # Folded.
  keywords: str  # Every keyword, folded, each word with a leading space.


class PurchaseCategorySearchNames(Protocol):
  """The translated names the index is built from: the reader's locale (purchase_category_names.PurchaseCategoryNames)."""

  def category(self, code: PurchaseCategoryCode) -> str: ...
  def group(self, group: PurchaseCategoryGroup) -> str: ...


def _keywords_of(code: PurchaseCategoryCode) -> str:
  words = PURCHASE_CATEGORY_KEYWORDS.get(code)
  # '=' only tells the line matcher to match a whole word; search ignores it.
  return "".join(f" {fold_search_text(word.removeprefix('='))}" for word in (*words.strong, *words.weak)) if words else ""


_KEYWORDS = {code: _keywords_of(code) for code in PURCHASE_CATEGORY_CODES}


def build_purchase_category_search_index(names: PurchaseCategorySearchNames) -> list[PurchaseCategorySearchEntry]:
  """The index, in display order. Build it once per locale."""
  return [
    PurchaseCategorySearchEntry(
      code=category.code,
      name=f" {fold_search_text(names.category(category.code))}",
      group_name=fold_search_text(names.group(category.group)),
      keywords=_KEYWORDS.get(category.code, ""),
    )
    for category in PURCHASE_CATEGORIES
  ]


def _tier_of(entry: PurchaseCategorySearchEntry, word: str) -> int | None:
  """How well one typed word matches an entry: 0 is best, None is no match."""
  if f" {word}" in entry.name:
    return 0
  if word in entry.name:
    return 1
  if word in entry.group_name:
    return 2
  if f" {word}" in entry.keywords:
    return 3
  return None


def search_purchase_categories(index: Sequence[PurchaseCategorySearchEntry], query: str) -> list[PurchaseCategoryCode]:
  """The codes matching the query, best first. An empty query matches every category, in display order."""
  words = fold_search_text(query).split()
  if not words:
    return [entry.code for entry in index]
  hits: list[tuple[int, PurchaseCategoryCode]] = []
  for entry in index:
    tiers = [_tier_of(entry, word) for word in words]
    if None not in tiers:
      hits.append((sum(tier for tier in tiers if tier is not None), entry.code))
  return [code for _, code in sorted(hits, key=lambda hit: hit[0])]
