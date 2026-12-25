"""What an underlag bought, proposed from evidence the system already holds (port of
src/lib/categories/propose-purchase-category.ts, ported early by purchasing.delta.06). Pure and deterministic: no model
call, no I/O.

The evidence ladder, first match wins:

  1. A person's own choice for this underlag (the override): 'Ditt val'.
  1b. A person's instruction for the supplier ("varje gång"): 'Ditt val', source 'instruction'. It outranks everything
     learned below, never a choice on a single underlag. When the person put their own words on this one underlag, those
     are more specific and may say otherwise, so it answers nothing and the person decides (crm#1533).
  2. Not a purchase (a letter from a myndighet, a contract): no proposal.
  3. The counterparty's booked history, when its dominant account maps to exactly one category: 'Stark' with enough clean
     hits, 'Trolig' with fewer. The document's own lines outrank it when they clearly say something else. When the account
     is shared by several categories, clean history and the document agreeing on one of them is also 'Stark'.
  4. The lines: keywords on the line descriptions, weighed by amount; one category must carry most of the document.
  5. A suggested account that maps to exactly one category.
  6. The merchant kind when it means one category, or narrows to one together with the accounts above.

Anything ambiguous answers None rather than a guess. The taxonomy is country-neutral; the accounts are read through a
country pack (Sweden's BAS map by default). purchase_category_alternatives reads the same evidence for a person choosing
by hand: what else it points to besides the proposal, never a guess.
"""

import math
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, TypedDict, cast

from api.accounts.bas_data.purchase_category_accounts import SE_PURCHASE_CATEGORY_PACK
from api.common.zod import js_trim
from api.supplier_invoices.purchase_categories import PURCHASE_CATEGORY_CODES, PurchaseCategoryAccountPack, PurchaseCategoryCode, is_purchase_category_code
from api.supplier_invoices.purchase_category_keywords import MERCHANT_KIND_CATEGORIES, PURCHASE_CATEGORY_KEYWORDS, SUPPLIER_NAME_KINDS

type PurchaseCategorySource = Literal["person", "instruction", "counterparty", "account", "merchant_category", "lines"]

# How much the proposal rests on, in the words the inbox shows.
type PurchaseCategoryLevel = Literal["Ditt val", "Stark", "Trolig"]


class PurchaseCategoryProposal(TypedDict):
  code: PurchaseCategoryCode
  source: PurchaseCategorySource
  level: PurchaseCategoryLevel


class PurchaseCategoryAlternative(TypedDict):
  """A category the evidence points to besides the proposal, and the evidence it rests on."""

  code: PurchaseCategoryCode
  source: PurchaseCategorySource


class PurchaseCategoryLineInput(TypedDict, total=False):
  description: str | None
  lineTotal: Any


class CounterpartyEvidence(TypedDict):
  account: str
  cleanHits: float


class PurchaseCategoryExtraction(TypedDict, total=False):
  documentKind: str | None
  merchantCategory: str | None
  lineItems: Sequence[PurchaseCategoryLineInput] | None
  supplierName: str | None


class PurchaseCategoryInput(TypedDict, total=False):
  # The code a person chose for this underlag, if any. Unknown codes are ignored.
  override: str | None
  # The code a person said once for every underlag from this supplier ("varje gång"). Unknown codes are ignored.
  supplierInstruction: str | None
  # A person's own words about this one underlag. Only whether there are any counts.
  personNote: str | None
  # The counterparty's dominant booked account and its clean hits (occurrences minus corrections).
  counterparty: CounterpartyEvidence | None
  # What extraction read off the document.
  extraction: PurchaseCategoryExtraction | None
  # An account suggested for the purchase (a supplier's default, an agent's line account).
  suggestedAccount: str | None


STRONG_MIN_CLEAN_HITS = 3
"""Clean hits a counterparty needs before its history counts as strong."""

LINE_DOMINANT_SHARE = 0.6
"""Share of the document's line value one category must carry for the lines to decide."""

LINE_ALTERNATIVE_SHARE = 0.25
"""Share of the document's line value a category needs before the lines offer it as an alternative."""

MAX_PURCHASE_CATEGORY_ALTERNATIVES = 3
"""Alternatives the picker offers beside the proposal, at most."""

# Document kinds that are not purchases: nothing to categorise.
_NOT_PURCHASES = frozenset({"government_letter", "other"})


# ── Keyword matching ──────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _Keyword:
  text: str
  # Letters in the keyword, the tie-breaker: the more specific word wins.
  weight: int
  mode: Literal["word", "prefix", "substring"]


def normalize_category_text(raw: str) -> str:
  """Lower case, punctuation to single spaces, diacritics kept, padded with spaces."""
  lowered = unicodedata.normalize("NFC", raw).lower()
  folded = " ".join("".join(ch if unicodedata.category(ch)[0] in "LN" else " " for ch in lowered).split())
  return f" {folded} " if folded else ""


def _compile(raw: str) -> _Keyword:
  forced_word = raw.startswith("=")
  text = normalize_category_text(raw[1:] if forced_word else raw).strip()
  weight = len(text.replace(" ", ""))
  return _Keyword(text, weight, "word" if forced_word or weight < 5 else "prefix" if " " in text else "substring")


def _match_keyword(padded: str, keyword: _Keyword) -> bool:
  if keyword.mode == "word":
    return f" {keyword.text} " in padded
  if keyword.mode == "prefix":
    return f" {keyword.text}" in padded
  return keyword.text in padded


_COMPILED: dict[Literal["strong", "weak"], tuple[tuple[PurchaseCategoryCode, tuple[_Keyword, ...]], ...]] = {
  "strong": tuple(
    (code, tuple(map(_compile, PURCHASE_CATEGORY_KEYWORDS[code].strong))) for code in PURCHASE_CATEGORY_CODES if code in PURCHASE_CATEGORY_KEYWORDS
  ),
  "weak": tuple((code, tuple(map(_compile, PURCHASE_CATEGORY_KEYWORDS[code].weak))) for code in PURCHASE_CATEGORY_CODES if code in PURCHASE_CATEGORY_KEYWORDS),
}
_COMPILED_NAME_KINDS = {kind: tuple(map(_compile, words)) for kind, words in SUPPLIER_NAME_KINDS.items()}


def _winners_in_tier(padded: str, tier: Literal["strong", "weak"]) -> set[PurchaseCategoryCode]:
  """The categories whose longest matching keyword in the tier is the longest of all: several on a tie."""
  best = 0
  winners: set[PurchaseCategoryCode] = set()
  for code, keywords in _COMPILED[tier]:
    for keyword in keywords:
      if keyword.weight < best or not _match_keyword(padded, keyword):
        continue
      if keyword.weight > best:
        best = keyword.weight
        winners = set()
      winners.add(code)
  return winners


def category_of_line(description: str | None) -> PurchaseCategoryCode | None:
  """The category one line's text names: the longest strong keyword, else the longest weak one. None when nothing
  matches or two categories tie."""
  padded = normalize_category_text(description or "")
  if not padded:
    return None
  winners = _winners_in_tier(padded, "strong") or _winners_in_tier(padded, "weak")
  return next(iter(winners)) if len(winners) == 1 else None


def _amount(value: Any) -> float:
  if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
    return 0.0
  number = float(value)
  return abs(number) if math.isfinite(number) else 0.0


def line_category_shares(lines: Sequence[PurchaseCategoryLineInput] | None) -> list[tuple[PurchaseCategoryCode, float]]:
  """Each category the lines name, with its share of all lines (by amount, by count when the document has no amounts;
  the undecided lines count in the whole), largest first. On a tie the category of the earlier line comes first."""
  if not lines:
    return []
  weights = [_amount(line.get("lineTotal")) for line in lines]
  if all(w == 0 for w in weights):
    weights = [1.0] * len(lines)
  total = 0.0
  for w in weights:
    total += w
  score: dict[PurchaseCategoryCode, float] = {}
  for line, weight in zip(lines, weights, strict=True):
    code = category_of_line(line.get("description"))
    if code:
      score[code] = score.get(code, 0.0) + weight
  return sorted(((code, value / total) for code, value in score.items()), key=lambda s: -s[1])


def dominant_line_category(lines: Sequence[PurchaseCategoryLineInput] | None) -> PurchaseCategoryCode | None:
  """The category the lines are about: one category must carry LINE_DOMINANT_SHARE of all lines, the undecided ones
  included. A receipt where the only line we recognise is the shipping fee says nothing about the rest of the bag."""
  shares = line_category_shares(lines)
  return shares[0][0] if shares and shares[0][1] >= LINE_DOMINANT_SHARE else None


def merchant_kind_of_supplier_name(name: str | None) -> str | None:
  """The merchant kind a supplier name gives away by a generic word in it, if any."""
  padded = normalize_category_text(name or "")
  if not padded:
    return None
  kinds = [kind for kind, words in _COMPILED_NAME_KINDS.items() if any(_match_keyword(padded, w) for w in words)]
  return kinds[0] if len(kinds) == 1 else None


def _merchant_kind_categories(extraction: PurchaseCategoryExtraction) -> tuple[PurchaseCategoryCode, ...]:
  """The categories the merchant kind can mean: extraction's merchantCategory, else a generic word in the supplier's
  name. Several when the kind cannot decide alone (a restaurant)."""
  read = extraction.get("merchantCategory")
  kind = read if read and read != "other" else merchant_kind_of_supplier_name(extraction.get("supplierName"))
  return MERCHANT_KIND_CATEGORIES.get(kind, ()) if kind else ()


# ── The proposal ──────────────────────────────────────────────────────────────────────────────────────────────────


def _propose(code: PurchaseCategoryCode, source: PurchaseCategorySource, level: PurchaseCategoryLevel) -> PurchaseCategoryProposal:
  return {"code": code, "source": source, "level": level}


def _extraction_of(input_: PurchaseCategoryInput) -> PurchaseCategoryExtraction:
  return input_.get("extraction") or {}


def propose_purchase_category(input_: PurchaseCategoryInput, pack: PurchaseCategoryAccountPack = SE_PURCHASE_CATEGORY_PACK) -> PurchaseCategoryProposal | None:
  override = input_.get("override")
  if is_purchase_category_code(override):
    return _propose(override, "person", "Ditt val")
  instruction = input_.get("supplierInstruction")
  if is_purchase_category_code(instruction):
    # The supplier's default against the person's words on this underlag: theirs to decide.
    if js_trim(input_.get("personNote") or ""):
      return None
    return _propose(instruction, "instruction", "Ditt val")

  extraction = _extraction_of(input_)
  if extraction.get("documentKind") in _NOT_PURCHASES:
    return None

  lines = dominant_line_category(extraction.get("lineItems"))

  counterparty = input_.get("counterparty")
  from_history = pack.categories_for(counterparty["account"]) if counterparty else ()
  strong = counterparty is not None and counterparty["cleanHits"] >= STRONG_MIN_CLEAN_HITS
  if len(from_history) == 1:
    if lines and lines != from_history[0]:
      return _propose(lines, "lines", "Trolig")
    return _propose(from_history[0], "counterparty", "Stark" if strong else "Trolig")

  from_kind = _merchant_kind_categories(extraction)

  # A shared account and the document agreeing on one of its categories.
  if len(from_history) > 1 and strong:
    if lines and lines in from_history:
      return _propose(lines, "counterparty", "Stark")
    if not lines:
      agreed = [code for code in from_kind if code in from_history]
      if len(agreed) == 1:
        return _propose(agreed[0], "counterparty", "Stark")

  if lines:
    return _propose(lines, "lines", "Trolig")

  suggested = input_.get("suggestedAccount")
  from_account = pack.categories_for(suggested) if suggested else ()
  if len(from_account) == 1:
    return _propose(from_account[0], "account", "Trolig")

  if len(from_kind) == 1:
    return _propose(from_kind[0], "merchant_category", "Trolig")
  if len(from_kind) > 1:
    # The accounts cannot decide alone (several candidates each), but together with the merchant kind they may leave
    # exactly one.
    accounts = {*from_history, *from_account}
    narrowed = [code for code in from_kind if code in accounts]
    if len(narrowed) == 1:
      return _propose(narrowed[0], "merchant_category", "Trolig")
  return None


# ── Alternatives ──────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class _Tally:
  source: PurchaseCategorySource
  sources: int
  specific: bool
  position: int


def _evidence_candidates(input_: PurchaseCategoryInput, pack: PurchaseCategoryAccountPack) -> list[PurchaseCategoryAlternative]:
  """Every category the learned evidence names, best first: those two sources agree on before those one source names;
  then those a source names alone before those it names among several (a shared account like 5410 says computers,
  furniture or tools, and says them equally); then in the order of the ladder."""
  extraction = _extraction_of(input_)
  counterparty = input_.get("counterparty")
  suggested = input_.get("suggestedAccount")
  history = pack.categories_for(counterparty["account"]) if counterparty else ()
  lines = tuple(code for code, share in line_category_shares(extraction.get("lineItems")) if share >= LINE_ALTERNATIVE_SHARE)
  account = pack.categories_for(suggested) if suggested else ()
  kind = _merchant_kind_categories(extraction)
  # The last field: the source names this category alone. Each line names one category, however many lines there are.
  sources: tuple[tuple[PurchaseCategorySource, tuple[PurchaseCategoryCode, ...], bool], ...] = (
    ("counterparty", history, len(history) == 1),
    ("lines", lines, True),
    ("account", account, len(account) == 1),
    ("merchant_category", kind, len(kind) == 1),
  )
  tally: dict[PurchaseCategoryCode, _Tally] = {}
  position = 0
  for source, codes, specific in sources:
    for code in codes:
      seen = tally.get(code)
      if seen:
        seen.sources += 1
        seen.specific = seen.specific or specific
      else:
        tally[code] = _Tally(source, 1, specific, position)
      position += 1
  ranked = sorted(tally.items(), key=lambda t: (-t[1].sources, not t[1].specific, t[1].position))
  return [{"code": code, "source": t.source} for code, t in ranked]


def purchase_category_alternatives(
  input_: PurchaseCategoryInput, pack: PurchaseCategoryAccountPack = SE_PURCHASE_CATEGORY_PACK, limit: int = MAX_PURCHASE_CATEGORY_ALTERNATIVES
) -> list[PurchaseCategoryAlternative]:
  """What else the evidence points to, for a person choosing by hand: never the proposal itself, at most `limit`. In
  order: the supplier's instruction, when a choice on this underlag outranks it; what the evidence alone proposes, when a
  person's word is the proposal; every other category the history, the lines, the suggested account or the merchant kind
  names (_evidence_candidates). A document that is not a purchase offers only a person's instruction."""
  proposal = propose_purchase_category(input_, pack)
  seen: set[str] = {proposal["code"]} if proposal else set()
  out: list[PurchaseCategoryAlternative] = []

  def add(code: PurchaseCategoryCode, source: PurchaseCategorySource) -> None:
    if code not in seen:
      seen.add(code)
      out.append({"code": code, "source": source})

  instruction = input_.get("supplierInstruction")
  if is_purchase_category_code(instruction):
    add(instruction, "instruction")
  own = propose_purchase_category(cast(PurchaseCategoryInput, {**input_, "override": None, "supplierInstruction": None}), pack)
  if own:
    add(own["code"], own["source"])
  if _extraction_of(input_).get("documentKind") not in _NOT_PURCHASES:
    for candidate in _evidence_candidates(input_, pack):
      add(candidate["code"], candidate["source"])
  return out[: max(0, limit)]
