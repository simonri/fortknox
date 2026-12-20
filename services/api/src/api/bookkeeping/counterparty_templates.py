"""Counterparty templates: per-company learned bookings keyed by counterparty (port of
lib/bookkeeping/counterparty-templates.ts).

Normalization of bank descriptors to a canonical counterparty key, the four-tier matcher (exact alias, exact
normalized, token subset, fuzzy Levenshtein), the MappingResult builders (legacy single pair, multi-line pattern, and
the mirrored refund shapes), the learning path (insertOrUpdateTemplate, upsertCounterpartyTemplate) and the SIE
history import (populateTemplatesFromSieVouchers).

JS semantics kept where the TS relied on them: regexes go through js_re (ASCII \\b, \\d and \\w, JS \\s), lengths are
UTF-16 code units, numbers compute in doubles (js_math_round for Math.round) and leave as Decimal at the MappingResult
boundary (from_double), like the booking templates. Templates are the PostgREST JSON shape of
categorization_templates rows (rows.pg_row: confidence a number, dates as text, jsonb as is).

The rows are read and written with SQL; each write runs in its own savepoint so a failure is logged and reported as
`False` without aborting the caller's transaction, as a failed supabase-js call did.
"""

import math
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts import service as currency
from api.accounts.ops import sqlstate
from api.bookkeeping.bank_leg import BankSide, bank_side_of, is_money_ledger, learnable_bank_pair, settle_bank_leg
from api.bookkeeping.booking_templates import strip_bank_noise as strip_bank_method_phrases
from api.bookkeeping.gross_split import gross_vat, rate_of_stated_vat, treatment_for_rate
from api.bookkeeping.rows import pg_error_message, pg_row
from api.bookkeeping.service import CounterpartyTemplateMatch
from api.bookkeeping.skatteverket_payment import is_skatteverket_payment
from api.bookkeeping.vat_entries import (
  DEFAULT_REVERSE_CHARGE_KIND,
  RC_BASIS_OFFSET_ACCOUNT,
  ReverseChargeKind,
  bank_row_vat_lines,
  generate_reverse_charge_purchase_lines,
  is_import_basis_account,
  is_reverse_charge_basis_account,
  is_reverse_charge_vat_account,
  output_vat_treatment_of_account,
  resolve_reverse_charge_rate,
  reverse_charge_kind_for_basis_account,
  reverse_charge_purchases_on,
  vat_account_nature,
)
from api.bookkeeping.vat_registration import is_not_vat_registered, is_rate_bearing, read_vat_registration, vat_treatment_for_registration
from api.cash_accounts.card_ledger import is_card_ledger_account
from api.common.js_error import js_str
from api.common.js_json import js_stringify
from api.common.js_regex import js_re
from api.common.port_stub import PortStub
from api.common.shared_types import TRANSACTION_FALLBACK_DESCRIPTION, EntityType, MappingResult, VatJournalLine
from api.common.zod import js_trim
from api.dimensions import service as dimensions
from api.documents import service as documents
from api.money import from_double, js_math_round, round_ore_double, to_double

log = structlog.get_logger("counterparty-templates")

type CategorizationTemplateSource = Literal["sie_import", "user_approved", "sni_default", "auto_learned", "ai_corrected"]
type TemplateDirection = Literal["expense", "income", "unknown"]


def _utf16_len(s: str) -> int:
  """`s.length`: UTF-16 code units."""
  return len(s.encode("utf-16-le", "surrogatepass")) // 2


def _num(value: Any) -> float:
  """`Number(value)` for the numbers these templates carry (a JSON number, a Decimal, or null as 0)."""
  if value is None:
    return 0.0
  return to_double(value)


# ── Normalization ──────────────────────────────────────────────

# Month tokens (Swedish + English, abbreviated and full) that show up as a trailing period label on a bank-feed
# description ("Ngrok Mars", "Spotify januari") rather than as part of the merchant's identity.
TRAILING_MONTH_TOKENS: frozenset[str] = frozenset(
  {
    "jan",
    "feb",
    "mar",
    "apr",
    "maj",
    "may",
    "jun",
    "jul",
    "aug",
    "sep",
    "sept",
    "okt",
    "oct",
    "nov",
    "dec",
    "januari",
    "februari",
    "mars",
    "april",
    "juni",
    "juli",
    "augusti",
    "september",
    "oktober",
    "november",
    "december",
  }
)

_JS_WHITESPACE = js_re(r"\s+")
_INITIALS = re.compile(r"[A-ZÅÄÖ]{1,2}")


def strip_trailing_noise_tokens(s: str) -> str:
  """Strip trailing tokens that label *when/who* rather than *what merchant*: a month name, or a 1-2 letter all-caps
  personal initial ("ngrok JW", "Ngrok Mars" all describe the same merchant). Conservative by design: only a
  TRAILING token, only 1-2 char all-caps initials (3-letter brands like SEB/ICA and lowercased words survive), and at
  least one core token is always kept."""
  tokens = [t for t in _JS_WHITESPACE.split(js_trim(s)) if t]
  while len(tokens) > 1:
    last = tokens[-1]
    is_month = last.lower() in TRAILING_MONTH_TOKENS
    # Personal initials: 1-2 letters, all-caps in the ORIGINAL casing (before normalize_merchant_name lowercases).
    is_initials = _INITIALS.fullmatch(last) is not None
    if not is_month and not is_initials:
      break
    tokens.pop()
  return " ".join(tokens)


_BANK_PREFIX = js_re(r"^(BANKGIRO|SWISH|KORTKÖP|KORT\s*KÖP|PG|BG|AUTOGIRO|PLUSGIRO)\s*", "i")
_DATE = js_re(r"\b\d{2,4}[-/]?\d{2}[-/]?\d{2}\b", "g")
_INVOICE_REF = js_re(r"\b[F#]?\d{4,}\S*", "gi")
_INV = js_re(r"\bINV[-]?\d+", "gi")
_TRAILING_DIGITS = js_re(r"\s+\d{4,}\s*$", "g")


def _strip_bank_noise(raw: str) -> str:
  """Shared first stage: bank-feed noise that is never merchant identity."""
  s = _BANK_PREFIX.sub("", raw, count=1)  # bank transfer prefixes
  s = _DATE.sub("", s)  # dates (20240615, 2024-06-15, 24-06-15)
  s = _INVOICE_REF.sub("", s)  # invoice/reference numbers (F2024-001, #12345)
  s = _INV.sub("", s)  # INV-123
  s = _TRAILING_DIGITS.sub("", s)  # trailing 4+ digit sequences (card numbers, transaction refs)
  return js_trim(s)


# Payment processors whose card descriptors put the real merchant AFTER the star ("PAYPAL *SPOTIFY", "SQ *BLUE
# BOTTLE"). For every other star descriptor the merchant is the segment before it.
PROCESSOR_STAR_PREFIXES: frozenset[str] = frozenset({"paypal", "klarna", "izettle", "zettle", "iz", "sq", "sp", "sumup", "google", "stripe", "payu", "mollie"})
_NOT_KEY_CHAR = re.compile(r"[^a-z0-9åäöé]")


def _extract_card_descriptor_core(cleaned: str) -> str:
  """Reduce a card-network descriptor to its merchant segment ("ANTHROPIC* CLAUDE SUB SAN FRANCISCO" is the merchant
  "ANTHROPIC"). The tail after '*' varies between charges, so keeping it splinters every recurring subscription into a
  new counterparty each month. No '*' -> unchanged. Mirrored in SQL by normalize_counterparty_key()."""
  star = cleaned.find("*")
  if star == -1:
    return cleaned
  head = js_trim(cleaned[:star])
  tail = js_trim(cleaned[star + 1 :])
  head_key = _NOT_KEY_CHAR.sub("", head.lower())
  if head_key in PROCESSOR_STAR_PREFIXES and tail:
    return tail
  if _utf16_len(head_key) >= 3:
    return head
  return tail or head


def normalize_counterparty_name(raw: str) -> str:
  """Normalize a transaction description to a canonical counterparty name: bank prefixes, dates, invoice references,
  trailing digit sequences, card-descriptor tails and trailing period/initials tokens stripped, then the documents
  module's normalizeMerchantName (Swedish company suffixes, lowercasing)."""
  cleaned = _extract_card_descriptor_core(_strip_bank_noise(raw))
  return documents.normalize_merchant_name(strip_trailing_noise_tokens(cleaned))


def _has_letter(s: str) -> bool:
  return any(unicodedata.category(c).startswith("L") for c in s)


def names_counterparty(raw: str) -> bool:
  """Whether a bank descriptor names a counterparty at all. Some lines carry only the bank's payment-method wording
  and a number (Handelsbanken's "INTERNET BET 4"); such a line is neither learned nor matched. The phrases are the
  catalog matcher's list (booking_templates.strip_bank_noise). Nor does the title a row is stored with when the bank
  sent no text at all (TRANSACTION_FALLBACK_DESCRIPTION, "Okänd transaktion"): every such row carries it, whoever
  was paid."""
  if js_trim(raw).lower() == TRANSACTION_FALLBACK_DESCRIPTION.lower():
    return False
  return _has_letter(strip_bank_method_phrases(raw.lower()))


def mapping_pattern_names_counterparty(pattern: str) -> bool:
  """Whether a mapping rule's merchant pattern names a counterparty (names_counterparty). A learned rule stores the
  row's merchant text as an escaped regex literal, so the pattern is read back as text first. A rule learned from a
  text that only says how the money moved ("INSÄTTNING", "KORTKÖP") is about no one (crm#1707)."""
  return names_counterparty(mapping_pattern_text(pattern))


_ESCAPED = js_re(r"\\(.)", "g")


def mapping_pattern_text(pattern: str) -> str:
  """A learned rule's merchant pattern (an escaped regex literal) read back as the text it was learned from."""
  return _ESCAPED.sub(lambda m: m.group(1), pattern)


def counterparty_token_set(raw: str) -> set[str]:
  """Full normalized token set of a descriptor WITHOUT the card-core reduction (feeds the token_subset tier only)."""
  full = documents.normalize_merchant_name(_strip_bank_noise(raw))
  return {t for t in full.split(" ") if t}


# A billing reference glued onto the name with '-' or '#' that changes with every charge ("Microsoft-G187" one month,
# "Microsoft-G194" the next, crm#1552). One to three letters and at least three digits, so "OK-Q8" keeps its digit.
_GLUED_REFERENCE = js_re(r"([A-Za-zÅÄÖåäö])[-#][A-Za-z]{1,3}\d{3,}\b", "g")


def _without_glued_reference(raw: str) -> str:
  return _GLUED_REFERENCE.sub(lambda m: m.group(1), raw)


def reference_free_key(raw: str) -> str:
  """The counterparty key of a descriptor without its glued billing reference. Matching and learning only: the
  persisted key (normalize_counterparty_name, mirrored in SQL) is unchanged."""
  return normalize_counterparty_name(_without_glued_reference(raw))


def _carries_glued_reference(raw: str) -> bool:
  return _without_glued_reference(raw) != raw


def _templates_by_reference_free_alias(templates: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
  """Templates by the reference-free key of the bank texts they were learned from (their raw aliases), for aliases
  that carried a glued reference. Of two templates with one such key, the one with the most bookings behind it."""
  by_key: dict[str, dict[str, Any]] = {}
  for tmpl in templates:
    for alias in tmpl.get("counterparty_aliases") or []:
      if not _carries_glued_reference(alias):
        continue
      key = reference_free_key(alias)
      held = by_key.get(key)
      if _utf16_len(key) >= 2 and (held is None or tmpl["occurrence_count"] > held["occurrence_count"]):
        by_key[key] = tmpl
  return by_key


# Tokens too generic to identify a merchant on their own: month labels, commerce noise, and geo words.
GENERIC_TOKENS: frozenset[str] = TRAILING_MONTH_TOKENS | {
  "subscription",
  "subscr",
  "abonnemang",
  "betalning",
  "payment",
  "purchase",
  "online",
  "store",
  "shop",
  "butik",
  "faktura",
  "invoice",
  "sweden",
  "sverige",
  "stockholm",
  "göteborg",
  "goteborg",
  "malmö",
  "malmo",
}
_DIGITS = re.compile(r"[0-9]+")


# What the card rails staple onto every purchase, as the key normalizer leaves it ("Kortköp/uttag" becomes one word,
# some banks lead with a bare "KORT", and the card's own token "K8066" rides along). They say HOW the row was paid,
# never WHO was paid. A bare "uttag" stays: it can be what the row is ("Eget uttag").
CARD_RAIL_TOKENS: frozenset[str] = frozenset({"kortköputtag", "kortkoputtag", "kortköp", "kortkop", "kort"})
_CARD_TOKEN = js_re(r"^k\d{4}$")


def _without_rails(tokens: Sequence[str]) -> list[str]:
  """A key's words without the card rails' wording: what is left says who was paid."""
  return [t for t in tokens if t not in CARD_RAIL_TOKENS and _CARD_TOKEN.search(t) is None]


def _name_tokens(tokens: Sequence[str]) -> list[str]:
  """The words that can name a merchant, in the order the line has them: no rails' wording, no generic commerce or
  place words, no bare numbers."""
  return [t for t in _without_rails(tokens) if t not in GENERIC_TOKENS and _DIGITS.fullmatch(t) is None]


def _distinctive_tokens(name: Sequence[str]) -> list[str]:
  """Distinctive = a name word long enough to identify a merchant."""
  return [t for t in name if _utf16_len(t) >= 4]


# A single shared token is thin evidence: the template must be backed by real booking history before it is trusted.
MIN_SINGLE_TOKEN_OCCURRENCES = 3

# ── Display ───────────────────────────────────────────────────

# Swedish company suffixes that should be uppercased
UPPER_SUFFIXES: frozenset[str] = frozenset({"ab", "hb", "kb", "ek", "ef", "uf"})


def _capitalize(w: str) -> str:
  if not w:
    return w
  # charAt(0) is one UTF-16 code unit: an astral first character is half a surrogate pair, which toUpperCase leaves.
  if ord(w[0]) > 0xFFFF:
    return w
  return w[0].upper() + w[1:]


def format_counterparty_name(name: str) -> str:
  """Capitalize a normalized counterparty name for display: "telia sverige ab" -> "Telia Sverige AB"."""
  return " ".join(w.upper() if w in UPPER_SUFFIXES else _capitalize(w) for w in name.split(" "))


def _js_log2(x: float) -> float:
  """`Math.log2`: -Infinity at 0, NaN below it (Python's raises)."""
  if x == 0:
    return -math.inf
  if x < 0 or math.isnan(x):
    return math.nan
  return math.log2(x)


def calculate_confidence(occurrence_count: int) -> Decimal:
  """Logarithmic confidence: starts low, grows slowly, caps at 0.95."""
  raw = 0.3 + _js_log2(occurrence_count + 1) * 0.15
  return from_double(js_math_round(min(raw, 0.95) * 100) / 100)


# ── Source Priority ───────────────────────────────────────────

SOURCE_PRIORITY: dict[str, int] = {
  "sni_default": 0,
  "auto_learned": 1,
  "sie_import": 2,
  "user_approved": 3,
  # AI-corrected templates carry explicit user validation, so they rank equal to user_approved.
  "ai_corrected": 3,
}


def resolve_source(existing: CategorizationTemplateSource, incoming: CategorizationTemplateSource) -> CategorizationTemplateSource:
  return incoming if SOURCE_PRIORITY[incoming] >= SOURCE_PRIORITY[existing] else existing


# ── Counterparty Template ID Convention ──────────────────────

COUNTERPARTY_PREFIX = "counterparty:"


def is_counterparty_template_id(id_: str) -> bool:
  return id_.startswith(COUNTERPARTY_PREFIX)


def extract_counterparty_id(id_: str) -> str:
  return id_[len(COUNTERPARTY_PREFIX) :]


def to_counterparty_template_id(id_: str) -> str:
  return COUNTERPARTY_PREFIX + id_


# ── VAT Account Mapping ──────────────────────────────────────

VAT_ACCOUNT_TREATMENT: dict[str, str] = {
  "2611": "standard_25",
  "2621": "reduced_12",
  "2631": "reduced_6",
  "2641": "standard_25",
  "2645": "reverse_charge",
  "2614": "reverse_charge",
  "2624": "reverse_charge",
  "2634": "reverse_charge",
}

# Reverse-charge/import VAT accounts (fiktiv in-/utgående moms). They net to zero inside a voucher, so SIE pattern
# extraction must not count them as deductible VAT.
_REVERSE_CHARGE_VAT_ACCOUNTS: frozenset[str] = frozenset({"2614", "2624", "2634", "2615", "2625", "2635", "2645", "2647"})

# What a template stores for moms its bookings carried that is no one Swedish rate of the net: part of the purchase
# without moms or at another rate (a mixed invoice). Never stored as none: the deductible moms would be dropped on every
# replay. See has_unknown_vat.
UNKNOWN_VAT: Literal["unknown"] = "unknown"


# Livsmedel VAT dropped from 12% to 6% on 2026-04-01 (Prop. 2025/26:55); restaurant/hotel/camping stay at 12%. A 12%
# template not confirmed since the transition is review-gated until a post-transition approval refreshes
# last_seen_date.
REDUCED_12_TRANSITION_DATE = "2026-04-01"


def _is_stale_reduced12_match(has_reduced12: bool, transaction_date: str, last_seen_date: str | None) -> bool:
  if not has_reduced12:
    return False
  # ISO yyyy-mm-dd strings: plain comparison is chronological
  if transaction_date < REDUCED_12_TRANSITION_DATE:
    return False
  return not last_seen_date or last_seen_date < REDUCED_12_TRANSITION_DATE


# ── Lookup ─────────────────────────────────────────────────────


def _raw_name(transaction: Mapping[str, Any]) -> Any:
  # Identity anchors on the immutable bank original, not the working title (the ingest boundary strips the trailing
  # channel phrase off description, and users can rename it).
  return transaction.get("merchant_name") or transaction.get("original_description") or transaction.get("description")


async def find_counterparty_template(session: AsyncSession, company_id: UUID | str, transaction: Mapping[str, Any]) -> CounterpartyTemplateMatch | None:
  """Find a counterparty template matching a transaction (the batch matcher with a single-element list)."""
  results = await find_counterparty_templates_batch(session, company_id, [transaction])
  return results.get(transaction["id"])


async def find_counterparty_templates_batch(
  session: AsyncSession, company_id: UUID | str, transactions: Sequence[Mapping[str, Any]]
) -> dict[str, CounterpartyTemplateMatch]:
  """Batch counterparty template matching: one read, all matching in memory (_match_counterparty_templates), the
  matched templates' learned bags pruned once."""
  all_templates = await _fetch_active_templates(session, company_id)
  result = _match_counterparty_templates(all_templates, transactions)
  if not all_templates:
    return result

  # Every consumer of a match applies its learned bags, so the codes the registry no longer accepts are dropped here,
  # once, for the matched templates only.
  matched = list({m.template["id"]: m.template for m in result.values()}.values())
  pruned = {t["id"]: t for t in await prune_learned_template_dimensions(session, company_id, matched)}
  for tx_id, match in list(result.items()):
    template = pruned.get(match.template["id"])
    if template is not None and template is not match.template:
      result[tx_id] = replace(match, template=template)

  return result


async def find_switched_off_counterparty_rules(session: AsyncSession, company_id: UUID | str, transactions: Sequence[Mapping[str, Any]]) -> set[str]:
  """The bank rows (ids) a counterparty rule the company has switched off (paused, or removed: is_active false) would
  match, by the tiers an active rule is matched by. A reader that would otherwise propose from the counterparty's
  history asks here, so a switched-off rule silences that proposal too."""
  switched_off = await _fetch_all(session, _SWITCHED_OFF_TEMPLATES_SQL, {"c": str(company_id)})
  return set(_match_counterparty_templates(switched_off, transactions).keys())


async def read_switched_off_rules_by_name(session: AsyncSession, company_id: UUID | str) -> dict[str, list[dict[str, Any]]]:
  """The company's switched-off counterparty rules ({debit_account, credit_account}) by the names they answer to: each
  one's key and aliases, trimmed and lowercased. Read by mapping_rules_beside_switched_off (mapping_engine). Raises
  when the read fails."""
  rows = await _fetch_all(
    session,
    (
      "SELECT id, counterparty_name, counterparty_aliases, debit_account, credit_account FROM categorization_templates "
      + "WHERE company_id = :c AND is_active = false ORDER BY id"
    ),
    {"c": str(company_id)},
  )
  by_name: dict[str, list[dict[str, Any]]] = {}
  for row in rows:
    rule = {"debit_account": row["debit_account"], "credit_account": row["credit_account"]}
    names: dict[str | None, None] = {}
    for name in [row["counterparty_name"], *(row.get("counterparty_aliases") or [])]:
      names[js_trim(name).lower() if isinstance(name, str) else None] = None
    for name in names:
      if name:
        by_name[name] = [*by_name.get(name, []), rule]
  return by_name


def _match_counterparty_templates(all_templates: Sequence[dict[str, Any]], transactions: Sequence[Mapping[str, Any]]) -> dict[str, CounterpartyTemplateMatch]:
  """The four match tiers over templates already read: exact alias, exact normalized name (or a renamed template's
  alias, or the same name once a glued billing reference is gone), token subset (a shared first name word and every
  distinctive token agreeing, or the same name without the card rails' wording), fuzzy Levenshtein on the names
  without the rails' wording. A row that matches none has no entry."""
  result: dict[str, CounterpartyTemplateMatch] = {}
  if not all_templates:
    return result

  # A template learned from a line that names no one is identity-free: in the token and fuzzy tiers it would claim
  # any descriptor near its words.
  templates = [t for t in all_templates if names_counterparty(t["counterparty_name"])]

  # Alias lookup: an alias that equals another template's canonical counterparty_name must not shadow it.
  canonical_owner: dict[str, dict[str, Any]] = {}
  for tmpl in templates:
    canonical_owner[tmpl["counterparty_name"]] = tmpl
  alias_map: dict[str, dict[str, Any]] = {}
  for tmpl in templates:
    for alias in tmpl.get("counterparty_aliases") or []:
      owner = canonical_owner.get(alias)
      if owner is not None and owner["id"] != tmpl["id"]:
        continue
      alias_map[alias] = tmpl

  # Normalized name lookup, with a renamed template's aliases (and the keys a booking on the template taught it,
  # upsert_counterparty_template) behind every real counterparty_name.
  name_map: dict[str, dict[str, Any]] = {}
  for tmpl in templates:
    name_map[tmpl["counterparty_name"]] = tmpl
  for tmpl in templates:
    for alias in tmpl.get("counterparty_aliases") or []:
      if alias not in name_map:
        name_map[alias] = tmpl
  reference_free_alias_map = _templates_by_reference_free_alias(templates)

  # Each key split once for the token and fuzzy tiers below.
  keyed = []
  for tmpl in templates:
    tokens = tmpl["counterparty_name"].split(" ")
    name = _name_tokens(tokens)
    keyed.append((tmpl, tokens, " ".join(_without_rails(tokens)), name, _distinctive_tokens(name)))

  for tx in transactions:
    raw_name = _raw_name(tx)
    if not raw_name or not names_counterparty(raw_name):
      continue

    # A payment to Skatteverket books on the skattekonto by rule; a template learned from one, right or wrong, is
    # never offered for it (crm#1275).
    if is_skatteverket_payment(tx):
      continue

    normalized = normalize_counterparty_name(raw_name)
    if not normalized or _utf16_len(normalized) < 2:
      continue

    # 1. Exact alias match
    alias_match = alias_map.get(raw_name.lower())
    if alias_match is not None:
      result[tx["id"]] = CounterpartyTemplateMatch(alias_match, "exact_alias", min(_num(alias_match["confidence"]) * 1.0, 1))
      continue

    # 2. Exact normalized name match, also once a glued billing reference is gone on either side (crm#1552).
    reference_free = reference_free_key(raw_name)
    exact_match = name_map.get(normalized) or name_map.get(reference_free) or reference_free_alias_map.get(reference_free)
    if exact_match is not None:
      confidence = js_math_round(_num(exact_match["confidence"]) * 0.95 * 100) / 100
      result[tx["id"]] = CounterpartyTemplateMatch(exact_match, "exact_normalized", confidence)
      continue

    # 3. Token-subset match. One of the two has to find its own first name word in the other: a line and a learned
    #    key both lead with who was paid, and what follows (a product, a city) is shared by strangers. A key that is
    #    the same name once the rails' wording is gone is the same counterpart on another card.
    tx_tokens = counterparty_token_set(raw_name)
    core_tokens = normalized.split(" ")
    core_bare = " ".join(_without_rails(core_tokens))
    core_name = _name_tokens(core_tokens)
    core_distinct = _distinctive_tokens(core_name)
    token_best: dict[str, Any] | None = None
    token_best_shared: float = 0
    for tmpl, tmpl_tokens, tmpl_bare, tmpl_name, tmpl_distinct in keyed:
      occurrences = tmpl["occurrence_count"]
      same_name = len(core_name) > 0 and core_bare == tmpl_bare
      lead_shared = (len(core_name) > 0 and core_name[0] in tmpl_tokens) or (len(tmpl_name) > 0 and tmpl_name[0] in tx_tokens)
      template_in_tx = (
        lead_shared
        and len(tmpl_distinct) > 0
        and all(t in tx_tokens for t in tmpl_distinct)
        and (len(tmpl_distinct) >= 2 or occurrences >= MIN_SINGLE_TOKEN_OCCURRENCES)
      )
      core_in_template = (
        lead_shared
        and len(core_distinct) > 0
        and all(t in tmpl_tokens for t in core_distinct)
        and (len(core_distinct) >= 2 or occurrences >= MIN_SINGLE_TOKEN_OCCURRENCES)
      )
      if not same_name and not template_in_tx and not core_in_template:
        continue
      shared = math.inf if same_name else len(tmpl_distinct) if template_in_tx else len(core_distinct)
      if shared > token_best_shared or (shared == token_best_shared and token_best is not None and occurrences > token_best["occurrence_count"]):
        token_best_shared = shared
        token_best = tmpl
    if token_best is not None:
      confidence = js_math_round(_num(token_best["confidence"]) * 0.85 * 100) / 100
      result[tx["id"]] = CounterpartyTemplateMatch(token_best, "token_subset", confidence)
      continue

    # 4. Fuzzy Levenshtein match, on the names without the rails' wording: a shared tail ("k1631 kortköputtag") put
    #    any two short names within three edits of each other.
    best_match: dict[str, Any] | None = None
    best_distance = math.inf
    best_length = 0
    core_bare_len = _utf16_len(core_bare)
    for tmpl, _tokens, tmpl_bare, _name, _distinct in keyed:
      if not core_bare or not tmpl_bare:
        continue
      dist = documents.levenshtein_distance(core_bare, tmpl_bare)
      max_allowed = 2 if core_bare_len <= 10 else 3
      if dist <= max_allowed and dist < best_distance:
        best_distance = dist
        best_match = tmpl
        best_length = _utf16_len(tmpl_bare)
    if best_match is not None:
      similarity = 1 - best_distance / max(core_bare_len, best_length)
      confidence = js_math_round(_num(best_match["confidence"]) * similarity * 100) / 100
      result[tx["id"]] = CounterpartyTemplateMatch(best_match, "fuzzy", confidence)

  return result


def _is_uuid(value: str) -> bool:
  try:
    UUID(value)
  except (ValueError, TypeError, AttributeError):
    return False
  return True


async def load_counterparty_template_match(session: AsyncSession, company_id: UUID | str, template_id: str) -> CounterpartyTemplateMatch | None:
  """A template picked by id (the categorize doors' counterparty_template_id) as a match, its learned bags pruned like
  every other read that applies them. None when the id is not an active template of the company (an id Postgres
  cannot read as a uuid made the PostgREST read fail, which read as no row)."""
  if not _is_uuid(template_id):
    return None
  row = await _select_one(
    session,
    "SELECT * FROM categorization_templates WHERE id = CAST(:id AS uuid) AND company_id = :c AND is_active = true",
    {"id": template_id, "c": company_id},
  )
  if row is None:
    return None
  [template] = await prune_learned_template_dimensions(session, company_id, [row])
  return CounterpartyTemplateMatch(template, "exact_alias", _num(template["confidence"]))


def _has_codes(bag: Any) -> bool:
  return isinstance(bag, Mapping) and len(bag) > 0


async def prune_learned_template_dimensions(session: AsyncSession, company_id: UUID | str, templates: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """The templates without the learned dimension codes the registry no longer accepts. A learned bag is a
  suggestion, not a user decision: once its value is archived, or its dimension or value is gone, applying it would
  turn the next booking of a company with dimensions enabled into a DimensionValidationError. Such codes are dropped
  with a structured warning; active codes stay.

  "Not accepted" is exactly what the engine rejects: the bags go through validate_entry_dimensions itself (toggle
  gate, registry, fail-open). No bag, no query; nothing dropped, the same objects back.
  """
  bags: list[Any] = []
  for t in templates:
    bags.append(t.get("default_dimensions"))
    bags.extend(entry.get("dimensions") for entry in t.get("line_pattern") or [])
  bags = [b for b in bags if _has_codes(b)]
  if not bags:
    return templates

  try:
    async with session.begin_nested():
      await dimensions.validate_entry_dimensions(session, company_id, [{"dimensions": bag} for bag in bags])
    return templates
  except PortStub:
    raise
  except Exception as err:
    if not isinstance(err, dimensions.DimensionValidationError):
      # Same posture as the engine's own check: a failed lookup never blocks a booking, and the engine validates the
      # bag again anyway.
      log.warning(
        "learned dimension check failed, bags kept",
        companyId=str(company_id),
        error=pg_error_message(err) if isinstance(err, SQLAlchemyError) and hasattr(err, "orig") else str(err),
      )
      return templates
    issues: list[Mapping[str, Any]] = list(err.issues)

  def reason_for(dim_no: str, code: str) -> str | None:
    for issue in issues:
      if issue["sie_dim_no"] == dim_no and (issue["code"] is None or issue["code"] == code):
        return issue["reason"]
    return None

  out: list[dict[str, Any]] = []
  for template in templates:
    dropped: list[dict[str, Any]] = []

    def prune(bag: Any, dropped: list[dict[str, Any]] = dropped) -> Any:
      if not _has_codes(bag):
        return bag
      kept: dict[str, str] = {}
      changed = False
      for dim_no, code in dimensions.normalize_line_dimensions({"dimensions": bag}).items():
        reason = reason_for(dim_no, code)
        if reason:
          dropped.append({"sie_dim_no": dim_no, "code": code, "reason": reason})
          changed = True
        else:
          kept[dim_no] = code
      return kept if changed else bag

    default_dimensions = prune(template.get("default_dimensions"))
    line_pattern: list[Any] | None = None
    if template.get("line_pattern") is not None:
      line_pattern = []
      for entry in template["line_pattern"]:
        dims = prune(entry.get("dimensions"))
        if dims is entry.get("dimensions"):
          line_pattern.append(entry)
          continue
        rest = {k: v for k, v in entry.items() if k != "dimensions"}
        line_pattern.append({**rest, "dimensions": dims} if _has_codes(dims) else rest)
    if not dropped:
      out.append(template)
      continue

    log.warning(
      "learned dimension codes dropped: no longer active in the registry",
      companyId=str(company_id),
      templateId=template["id"],
      dropped=dropped,
    )
    pruned = {**template, "line_pattern": line_pattern if line_pattern is not None else template.get("line_pattern")}
    if "default_dimensions" in template or default_dimensions is not None:
      pruned["default_dimensions"] = default_dimensions
    out.append(pruned)
  return out


# ── Build MappingResult ────────────────────────────────────────


def is_settlement_account(account: str, money_ledgers: Sequence[str] = ()) -> bool:
  """Settlement accounts: bank/cash (19xx), receivables (1510), payables (2440), credit card (2890), and the company's
  own card ledgers when the caller knows them (money_ledgers: a card on 2899 or 2480 settles like 2890)."""
  return account.startswith("19") or account in ("1510", "2440", "2890") or account in money_ledgers


def legacy_template_direction(debit_account: str, credit_account: str, money_ledgers: Sequence[str] = ()) -> TemplateDirection:
  """Learned direction of a legacy (single debit/credit) template: expenses settle on the credit side, income on the
  debit side; 'unknown' when neither or both accounts look like settlement. `money_ledgers`: the company's card
  ledgers, which settle like 2890 does."""
  debit_settles = is_settlement_account(debit_account, money_ledgers)
  credit_settles = is_settlement_account(credit_account, money_ledgers)
  if credit_settles and not debit_settles:
    return "expense"
  if debit_settles and not credit_settles:
    return "income"
  return "unknown"


@dataclass(frozen=True, slots=True)
class PatternReverseChargePair:
  """A reverse-charge basis pair inside a learned line pattern: the basis leg (4531, 4535, 4515 and so on; ruta
  20-24) and its offset (4598, or a company's own 4599) on opposite sides with the same ratio, beside the cost lines.
  A replay books them apart (pattern_reverse_charge_lines) instead of sharing the payment over them."""

  basis: Mapping[str, Any]
  offset: Mapping[str, Any]
  kind: ReverseChargeKind
  rate: float


@dataclass(frozen=True, slots=True)
class PatternReplayPlan:
  """What a replay shares the payment over (`entries`: the pattern without the basis pair), the scale that makes the
  remaining business/tax ratios net to one again (`ratio_scale`), the basis pair it books apart (`rc_pair`), and the
  side the business and tax lines net on when they sit on both sides (`net_side`, None for a one-sided pattern)."""

  entries: list[Mapping[str, Any]]
  ratio_scale: float
  rc_pair: PatternReverseChargePair | None
  net_side: Literal["debit", "credit"] | None


def _ratio(entry: Mapping[str, Any]) -> float | None:
  """`entry.ratio` (undefined when the key is absent)."""
  return None if entry.get("ratio") is None else _num(entry["ratio"])


def _two_sided_net(entries: Sequence[Mapping[str, Any]]) -> tuple[float, Literal["debit", "credit"]] | None:
  """The net of a pattern's business and tax ratios when they sit on both sides (crm#1746): the payment is what the
  larger side covers beyond the other. None for a one-sided pattern, which replays exactly as before."""
  debit = 0.0
  credit = 0.0
  for e in entries:
    ratio = _ratio(e)
    if e.get("type") not in ("business", "tax") or ratio is None:
      continue
    if e.get("side") == "debit":
      debit += ratio
    else:
      credit += ratio
  if debit == 0 or credit == 0:
    return None
  return (debit - credit, "debit") if debit >= credit else (credit - debit, "credit")


_OFFSET_ACCOUNT = js_re(r"^4[45]9\d$")


def pattern_replay_plan(pattern: Sequence[Mapping[str, Any]]) -> PatternReplayPlan:
  """patternReplayPlan: the entries a replay shares the payment over and the reverse-charge basis pair it books
  apart. A pattern with an offsetting pair on both sides scales by the net of its sides."""
  for basis in pattern:
    basis_ratio = _ratio(basis)
    if basis.get("type") != "business" or basis_ratio is None:
      continue
    kind_and_rate = reverse_charge_kind_for_basis_account(basis["account"])
    if not kind_and_rate:
      continue
    offset = next(
      (
        e
        for e in pattern
        if e is not basis
        and e.get("type") == "business"
        and e.get("side") != basis.get("side")
        and _ratio(e) is not None
        and abs(_num(e["ratio"]) - basis_ratio) <= 0.0002
        # 4598 (BAS) or a company's own 4599; no basis account ends in 9x.
        and _OFFSET_ACCOUNT.search(e["account"]) is not None
      ),
      None,
    )
    if offset is None:
      continue
    entries = [e for e in pattern if e is not basis and e is not offset]
    two_sided = _two_sided_net(entries)
    shared = two_sided[0] if two_sided else sum((_ratio(e) or 0) for e in entries if e.get("type") in ("business", "tax"))
    # A pair with no cost line beside it has nothing to book the payment on.
    if shared <= 0:
      break
    pair = PatternReverseChargePair(basis, offset, kind_and_rate["kind"], kind_and_rate["rate"])
    return PatternReplayPlan(entries, 1 / shared, pair, two_sided[1] if two_sided else None)
  two_sided = _two_sided_net(pattern)
  # Lines that cancel out entirely book nothing for the payment: left as stored.
  if two_sided and two_sided[0] > 0:
    return PatternReplayPlan(list(pattern), 1 / two_sided[0], None, two_sided[1])
  return PatternReplayPlan(list(pattern), 1, None, None)


def pattern_reverse_charge_lines(pair: PatternReverseChargePair, purchases: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """patternReverseChargeLines: the complete reverse-charge set a pattern's basis pair stands for ({account, side,
  amount, description}), from generate_reverse_charge_purchase_lines on each purchase ({base, rate, kind,
  basis_base?}), the offset on the learned offset account. Oriented like the learned basis leg, so a pattern learned
  from a credit note reverses it; a caller's mirror applies on top."""
  as_learned = pair.basis.get("side") == "debit"
  out: list[dict[str, Any]] = []
  for purchase in purchases:
    for line in generate_reverse_charge_purchase_lines(
      base=purchase["base"], kind=purchase["kind"], rate=purchase.get("rate"), basis_base=purchase.get("basis_base")
    ):
      is_debit = line["debit_amount"] > 0
      out.append(
        {
          "account": pair.offset["account"] if line["account_number"] == RC_BASIS_OFFSET_ACCOUNT else line["account_number"],
          "side": "debit" if is_debit == as_learned else "credit",
          "amount": line["debit_amount"] if is_debit else line["credit_amount"],
          "description": line.get("line_description") or "",
        }
      )
  return out


def pattern_direction(pattern: Sequence[Mapping[str, Any]]) -> TemplateDirection:
  """Learned direction of a multi-line pattern: read off the business sides. A reverse-charge basis pair has a leg on
  each side; the cost lines beside it carry the direction."""
  business = [e for e in pattern_replay_plan(pattern).entries if e.get("type") == "business"]
  if not business:
    return "unknown"
  debit_count = sum(1 for b in business if b.get("side") == "debit")
  if debit_count == len(business):
    return "expense"
  if debit_count == 0:
    return "income"
  return "unknown"


def _learned_direction(tmpl: Mapping[str, Any], money_ledgers: Sequence[str] = ()) -> TemplateDirection:
  pattern = tmpl.get("line_pattern")
  if pattern:
    return pattern_direction(pattern)
  return legacy_template_direction(tmpl["debit_account"], tmpl["credit_account"], money_ledgers)


def _template_bank_side(tmpl: Mapping[str, Any], transaction_amount: Any, money_ledgers: Sequence[str] = ()) -> BankSide:
  """The side of a learned template that holds its bank leg when it is replayed on a transaction of this sign: an
  expense-learned template settled on its credit account and an income-learned one on its debit account, also when
  a refund mirrors it; a template of unknown direction follows the transaction's sign."""
  learned = _learned_direction(tmpl, money_ledgers)
  if learned == "expense":
    return "credit"
  if learned == "income":
    return "debit"
  return bank_side_of(transaction_amount)


def bind_template_to_settlement_account(
  tmpl: Mapping[str, Any], transaction_amount: Any, settlement_account: str, money_ledgers: Sequence[str] = ()
) -> dict[str, Any]:
  """bindTemplateToSettlementAccount: a learned template as it books on this transaction, its bank leg on the
  transaction's own settlement ledger instead of the cash ledger it happened to be learned on (crm#1046)."""
  return settle_bank_leg(tmpl, _template_bank_side(tmpl, transaction_amount, money_ledgers), settlement_account, money_ledgers)  # type: ignore[return-value]


def _vat_line(account_number: str, debit: float, credit: float, description: str, **extra: Any) -> VatJournalLine:
  return {
    "account_number": account_number,
    "debit_amount": from_double(float(debit)),
    "credit_amount": from_double(float(credit)),
    "description": description,
    **extra,  # type: ignore[typeddict-item]
  }


def _learned_reverse_charge_lines(abs_amount: float) -> list[dict[str, Any]]:
  """The reverse-charge lines a legacy (single-pair) template replays: the complete set, basis pair included. The
  template stores no supplier country, so the basis lands on EU services (the mapping-rule default); a template whose
  business account reports the basis itself loses the pair when the booking door settles it with the chart."""
  return generate_reverse_charge_purchase_lines(base=abs_amount, kind=DEFAULT_REVERSE_CHARGE_KIND)


def _rc_basis_key(lines: Sequence[Mapping[str, Any]]) -> str:
  """The basis accounts (ruta 20-24) among reverse-charge lines, as one comparable key."""
  return ",".join(sorted(a for a in (line["account_number"] for line in lines) if is_reverse_charge_basis_account(a)))


def contradicts_learned_direction(tmpl: Mapping[str, Any], transaction_amount: Any) -> bool:
  """Whether a transaction of this sign runs against the template's learned direction: money in on an
  expense-learned template (a supplier's refund) or money out on an income-learned one (a customer refunded). The
  booking mirrors such a match, and the row's proposal, the review policy and the MCP suggestion tool say so before it
  is booked (crm#1598)."""
  learned = _learned_direction(tmpl)
  is_expense = transaction_amount < 0
  return (learned == "expense" and not is_expense) or (learned == "income" and is_expense)


def _abs_sek_amount(transaction: Mapping[str, Any]) -> float:
  # Journal lines are always booked in SEK: template amounts come from the SEK-resolved amount.
  return abs(
    to_double(currency.resolve_sek_amount(transaction["amount"], transaction.get("amount_sek"), transaction.get("currency"), transaction.get("exchange_rate")))
  )


def _learned_bag(tmpl: Mapping[str, Any]) -> dict[str, Any]:
  bag = tmpl.get("default_dimensions")
  return {"dimensions": bag} if _has_codes(bag) else {}


def build_mapping_result_from_counterparty_template(
  match: CounterpartyTemplateMatch,
  transaction: Mapping[str, Any],
  _entity_type: EntityType,
  vat_registered: bool | None = None,
) -> MappingResult:
  """Convert a counterparty template match into a MappingResult. When the transaction's sign contradicts the
  template's learned direction (contradicts_learned_direction), the match is mirrored instead (settle against the
  bank, reduce the business account), flagged requires_review, and marked direction_mismatch so it is never learned
  back into the template."""
  tmpl = match.template
  is_expense = to_double(transaction["amount"]) < 0
  mirror = contradicts_learned_direction(tmpl, to_double(transaction["amount"]))

  # Multi-line pattern path
  if tmpl.get("line_pattern"):
    return _build_multi_line_mapping_result(tmpl, match, transaction, mirror, vat_registered)

  # Legacy single debit/credit path.
  abs_amount = _abs_sek_amount(transaction)

  # The learned treatment resolved for the company's VAT registration.
  vat_treatment = vat_treatment_for_registration(tmpl.get("vat_treatment"), vat_registered)

  vat_lines = _learned_pair_vat_lines(tmpl.get("vat_account"), vat_treatment, abs_amount, is_expense, mirror)

  if mirror:
    return _build_legacy_mismatch_result(tmpl, match, vat_lines)

  is_private = tmpl["debit_account"] in ("2013", "2893")

  return {  # type: ignore[typeddict-item]
    "rule": None,
    "debit_account": tmpl["debit_account"],
    "credit_account": tmpl["credit_account"],
    "risk_level": "NONE",
    "confidence": from_double(float(match.confidence)),
    # Unknown moms books none of its own: the underlag's moms is stated in the review (has_unknown_vat).
    "requires_review": reviews_unknown_vat(tmpl, vat_registered)
    or _is_stale_reduced12_match(tmpl.get("vat_treatment") == "reduced_12", transaction["date"], tmpl.get("last_seen_date")),
    "default_private": is_private,
    "vat_lines": vat_lines,
    # The learned bag tags the business line (build_transaction_entry_lines); an explicitly supplied bag on the
    # categorize call overwrites it afterwards.
    **_learned_bag(tmpl),
    "description": f"Motpart: {tmpl['counterparty_name']} ({js_str(tmpl['occurrence_count'])} ggr)",
  }


def _learned_pair_vat_lines(vat_account: str | None, vat_treatment: str | None, abs_amount: float, is_expense: bool, mirror: bool) -> list[VatJournalLine]:
  """The moms a learned single pair books on this row: the lines a category or a catalog template books for the same
  row (bank_row_vat_lines). What the moms is comes from the pair, not from the row's sign: the moms account it was
  learned with says whether its booking carried utgående moms (a sale) or ingående moms (a purchase), and money
  running against that is the reversal of it, taken back on the same account (crm#1632). A pair learned with no moms
  account takes the side of its learned direction. Reverse charge replays the whole set on money out in the learned
  direction, the set reversed on a mirrored refund, nothing otherwise. `vat_treatment` is resolved for the company's
  VAT registration; unknown moms has no rate and books none."""
  # Money out in the learned direction, or money in mirrored against it.
  learned_purchase = is_expense != mirror
  if vat_treatment == "reverse_charge":
    if not learned_purchase:
      return []
    return bank_row_vat_lines(treatment=vat_treatment, abs_sek=abs_amount, nature="expense", reversal=mirror)
  nature = vat_account_nature(vat_account) or ("expense" if learned_purchase else "income")
  return bank_row_vat_lines(treatment=vat_treatment, abs_sek=abs_amount, nature=nature, reversal=(nature == "expense") != is_expense)


def _build_legacy_mismatch_result(tmpl: Mapping[str, Any], match: CounterpartyTemplateMatch, vat_lines: list[VatJournalLine]) -> MappingResult:
  """Mirrored result for a sign-mismatched legacy template match. Settlement and business accounts swap sides, and the
  moms follows the correction (_learned_pair_vat_lines): a refund of a purchase credits 2641, a refund to a customer
  debits the 26x1 its sale credited, and a reverse-charge credit note flips both fiktiv legs and the basis pair. The
  entry is review-gated either way."""
  return {  # type: ignore[typeddict-item]
    "rule": None,
    "debit_account": tmpl["credit_account"],
    "credit_account": tmpl["debit_account"],
    "risk_level": "NONE",
    "confidence": from_double(float(match.confidence)),
    "requires_review": True,
    "direction_mismatch": True,
    "default_private": False,
    "vat_lines": vat_lines,
    # A refund of a tagged expense reduces the same kostnadsställe/projekt.
    **_learned_bag(tmpl),
    "description": f"Motpart: {tmpl['counterparty_name']} (retur/återbetalning)",
  }


def _build_multi_line_mapping_result(
  tmpl: Mapping[str, Any],
  match: CounterpartyTemplateMatch,
  transaction: Mapping[str, Any],
  mirror: bool = False,
  vat_registered: bool | None = None,
) -> MappingResult:
  """A MappingResult from a multi-line pattern. VAT is computed from the rate, business/tax lines from their ratio
  against the non-VAT subtotal. A rounding difference goes to 3740 (Öresutjämning): on the business side when the
  ratios under-allocate, on the opposite side when they over-allocate (#1898). A reverse-charge basis pair is not
  shared out: the cost lines take the payment and the complete reverse-charge set is booked on it
  (pattern_replay_plan). The settlement line is the exact transaction amount."""
  pattern = tmpl["line_pattern"]
  plan = pattern_replay_plan(pattern)
  abs_amount = _abs_sek_amount(transaction)

  def side(s: str) -> str:
    # Sign mismatch: flip every learned side so the mirrored entry reduces what the original pattern built up.
    if not mirror:
      return s
    return "credit" if s == "debit" else "debit"

  # A non-registered company keeps no deductible or output VAT line; reverse-charge legs stay.
  def keeps_vat_entry(account: str) -> bool:
    return not is_not_vat_registered(vat_registered) or is_reverse_charge_vat_account(account)

  all_lines: list[VatJournalLine] = []

  # 1. VAT lines first (from rate, exact)
  total_vat = 0.0
  for entry in plan.entries:
    vat_rate = entry.get("vat_rate")
    if entry.get("type") == "vat" and vat_rate and keeps_vat_entry(entry["account"]):
      rate = _num(vat_rate)
      vat_amount = gross_vat(abs_amount, rate)
      total_vat += vat_amount
      s = side(entry["side"])
      all_lines.append(_vat_line(entry["account"], vat_amount if s == "debit" else 0, vat_amount if s == "credit" else 0, ""))

  # 2. Non-VAT subtotal
  non_vat_amount = js_math_round((abs_amount - total_vat) * 100) / 100

  # 3. Business/tax lines from ratios against the non-VAT subtotal
  non_vat_allocated = 0.0
  for entry in plan.entries:
    if entry.get("type") in ("business", "tax") and _ratio(entry) is not None:
      amount = js_math_round(non_vat_amount * _num(entry["ratio"]) * plan.ratio_scale * 100) / 100
      # On a two-sided pattern a line against the net side offsets the others: the lines net to the payment.
      non_vat_allocated += -amount if plan.net_side and entry.get("side") != plan.net_side else amount
      s = side(entry["side"])
      extra: dict[str, Any] = {}
      # Dimensions PR7: business lines carry the pattern's learned bag and the business_line marker an explicit
      # categorize bag tags; VAT/tax/rounding lines stay untagged.
      if entry.get("type") == "business":
        extra["business_line"] = True
        if entry.get("dimensions") is not None:
          extra["dimensions"] = entry["dimensions"]
      all_lines.append(_vat_line(entry["account"], amount if s == "debit" else 0, amount if s == "credit" else 0, "", **extra))

  # 3b. The reverse-charge set on the purchase, in place of the learned pair. It nets to zero, so it plays no part in
  #     the rounding below.
  if plan.rc_pair:
    purchase = {"base": non_vat_amount, "rate": plan.rc_pair.rate, "kind": plan.rc_pair.kind}
    for line in pattern_reverse_charge_lines(plan.rc_pair, [purchase]):
      s = side(line["side"])
      all_lines.append(_vat_line(line["account"], line["amount"] if s == "debit" else 0, line["amount"] if s == "credit" else 0, line["description"]))

  # 4. Rounding difference -> 3740
  total_allocated = js_math_round((total_vat + non_vat_allocated) * 100) / 100
  rounding_diff = js_math_round((abs_amount - total_allocated) * 100) / 100
  if rounding_diff != 0:
    # A positive diff under-allocated: 3740 fills the gap on the business side. A negative diff over-allocated
    # (three 0.3334 ratios on 100.00 kr give 100.02): 3740 offsets on the OPPOSITE side (#1898).
    first_business = next((e for e in plan.entries if e.get("type") == "business"), None)
    business_side = side(plan.net_side or (first_business["side"] if first_business is not None else "credit"))
    rounding_side = business_side if rounding_diff > 0 else ("credit" if business_side == "debit" else "debit")
    all_lines.append(
      _vat_line("3740", abs(rounding_diff) if rounding_side == "debit" else 0, abs(rounding_diff) if rounding_side == "credit" else 0, "Öresutjämning")
    )

  result: dict[str, Any] = {
    "rule": None,
    "debit_account": tmpl["credit_account"] if mirror else tmpl["debit_account"],
    "credit_account": tmpl["debit_account"] if mirror else tmpl["credit_account"],
    "risk_level": "NONE",
    "confidence": from_double(float(match.confidence)),
    # A moms line without a rate is skipped above: the review states it.
    "requires_review": mirror
    or reviews_unknown_vat(tmpl, vat_registered)
    or _is_stale_reduced12_match(
      any(e.get("type") == "vat" and e.get("vat_rate") is not None and _num(e["vat_rate"]) == 0.12 for e in pattern),
      transaction["date"],
      tmpl.get("last_seen_date"),
    ),
  }
  if mirror:
    result["direction_mismatch"] = True
  result.update(
    {
      "default_private": False,
      "vat_lines": all_lines,
      "all_lines_complete": True,
      "description": f"Motpart: {tmpl['counterparty_name']} (retur/återbetalning)"
      if mirror
      else f"Motpart: {tmpl['counterparty_name']} ({js_str(tmpl['occurrence_count'])} ggr)",
    }
  )
  return result  # type: ignore[return-value]


# ── Feedback / Upsert ──────────────────────────────────────────


@dataclass(slots=True)
class TemplateUpsertParams:
  """src/lib/bookkeeping/counterparty-templates.ts TemplateUpsertParams. `line_pattern` UNSET leaves the stored pattern
  (the TS's omitted key); `default_dimensions`: latest-explicit-wins, an empty or omitted bag leaves the stored one."""

  counterparty_name: str
  aliases: list[str]
  debit_account: str
  credit_account: str
  vat_treatment: str | None
  vat_account: str | None
  category: str | None
  occurrence_count: int
  confidence: Decimal | float
  last_seen_date: str | None
  source: CategorizationTemplateSource
  line_pattern: Any = None
  line_pattern_set: bool = False
  default_dimensions: dict[str, str] | None = None
  # company_settings.vat_registered as the caller read it. Only True lets a booking without moms correct a template at
  # a rate; a flag nobody read (None) says nothing either way.
  vat_registered: bool | None = None
  # The booking's moms are the template's own, as the caller established it (the categorize doors booked the template
  # as it replays, or the matcher's link found a verifikat with the template's moms).
  moms_as_template: bool = False


# Ordered by id, as the TS paged them (fetchAllRows): the alias maps' "first wins" and every tie-break read this order.
_ACTIVE_TEMPLATES_SQL = "SELECT * FROM categorization_templates WHERE company_id = :c AND is_active = true ORDER BY id"
_SWITCHED_OFF_TEMPLATES_SQL = "SELECT * FROM categorization_templates WHERE company_id = :c AND is_active = false ORDER BY id"


async def _fetch_all(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  """Every row of a read (fetchAllRows: one company holds more than PostgREST's 1,000-row page). A failed read raises,
  as fetchAllRows throws; it runs in a savepoint, so the caller's transaction stays usable."""
  async with session.begin_nested():
    rows = (await session.execute(text(sql), params)).mappings().all()
  return [pg_row(r) for r in rows]


async def _fetch_active_templates(session: AsyncSession, company_id: UUID | str) -> list[dict[str, Any]]:
  """Every active template of the company: an unpaged read returned an arbitrary 1,000, so a rule past the cut never
  matched and the SIE learner inserted a duplicate of it into the UNIQUE conflict."""
  return await _fetch_all(session, _ACTIVE_TEMPLATES_SQL, {"c": str(company_id)})


async def _select_one(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  try:
    async with session.begin_nested():
      row = (await session.execute(text(sql), params)).mappings().first()
  except SQLAlchemyError:
    # supabase-js handed back {data: null, error}; the TS read the data and ignored the error.
    return None
  return pg_row(row) if row is not None else None


async def find_template_by_key(session: AsyncSession, company_id: UUID | str, counterparty_name: str) -> dict[str, Any] | None:
  """The template that owns a learned key: by counterparty_name first, then by alias (a user rename moves the old key
  into counterparty_aliases, so re-approvals land on the renamed row)."""
  by_name = await _select_one(
    session,
    "SELECT * FROM categorization_templates WHERE company_id = :c AND counterparty_name = :n",
    {"c": company_id, "n": counterparty_name},
  )
  if by_name is not None:
    return by_name
  return await _select_one(
    session,
    (
      "SELECT * FROM categorization_templates WHERE company_id = :c AND is_active = true "
      + "AND counterparty_aliases @> ARRAY[CAST(:n AS text)] ORDER BY occurrence_count DESC LIMIT 1"
    ),
    {"c": company_id, "n": counterparty_name},
  )


async def _find_template_by_reference_free_key(session: AsyncSession, company_id: UUID | str, reference_free: str) -> dict[str, Any] | None:
  """The template a row with a glued billing reference belongs to: the one keyed by the reference-free name, else the
  one learned from the same name with another reference, as the matcher finds it."""
  if _utf16_len(reference_free) < 2:
    return None
  by_key = await find_template_by_key(session, company_id, reference_free)
  if by_key is not None:
    return by_key
  templates = await _fetch_active_templates(session, company_id)
  return _templates_by_reference_free_alias(templates).get(reference_free)


def same_pair_but_bank_ledger(existing: Mapping[str, Any], debit_account: str, credit_account: str, money_ledgers: Sequence[str] = ()) -> bool:
  """samePairButBankLedger: whether a booking teaches the same pair the template already holds. Which of the
  company's cash ledgers the money settled on is a fact of the transaction, not of the counterparty, so a pair that
  differs only in that bank leg is a re-approval (crm#1046). A pair of unknown direction is compared as stored; a
  company card's ledger (money_ledgers) is a bank leg like a 19xx one."""
  if existing["debit_account"] == debit_account and existing["credit_account"] == credit_account:
    return True

  def money(account: str) -> bool:
    return is_money_ledger(account, money_ledgers)

  direction = legacy_template_direction(debit_account, credit_account, money_ledgers)
  if direction == "expense":
    return existing["debit_account"] == debit_account and money(existing["credit_account"]) and money(credit_account)
  if direction == "income":
    return existing["credit_account"] == credit_account and money(existing["debit_account"]) and money(debit_account)
  return False


type MomsKind = Literal["none", "rated", "reverse_charge"]


def moms_kind_of_treatment(treatment: Any) -> MomsKind:
  """momsKindOfTreatment: the kind of moms a treatment books, the rate aside."""
  if treatment in ("reverse_charge", "reverse_charge_domestic"):
    return "reverse_charge"
  return "rated" if is_rate_bearing(treatment) or treatment == UNKNOWN_VAT else "none"


def moms_kind_of_template(template: Mapping[str, Any]) -> MomsKind:
  """momsKindOfTemplate: the kind of moms a counterparty template replays. A single pair replays its field; a pattern
  replays its own lines (a moms line at a rate), and only a basis pair books a reverse charge."""
  pattern = template.get("line_pattern")
  if not pattern:
    return moms_kind_of_treatment(template.get("vat_treatment"))
  if any(e.get("type") == "vat" and e.get("vat_rate") for e in pattern):
    return "rated"
  return "reverse_charge" if pattern_replay_plan(pattern).rc_pair else "none"


def _js_number_text(value: Any) -> str:
  """`${n}` of a JSON number."""
  return js_str(to_double(value)) if not isinstance(value, str) else value


def learned_moms(template: Mapping[str, Any]) -> str:
  """learnedMoms: the moms a template replays, or a booking teaches, as one value: none, a rate (standard_25,
  reduced_12, reduced_6), reverse_charge, 'unknown', or for a pattern with several moms lines their accounts and
  rates. Export and exempt book no moms line, so they are none."""
  pattern = template.get("line_pattern")
  if not pattern:
    treatment = template.get("vat_treatment")
    if treatment in ("reverse_charge", "reverse_charge_domestic"):
      return "reverse_charge"
    if treatment == UNKNOWN_VAT or is_rate_bearing(treatment):
      return treatment
    return "none"
  vat_entries = [e for e in pattern if e.get("type") == "vat"]
  if not vat_entries:
    return "reverse_charge" if pattern_replay_plan(pattern).rc_pair else "none"
  if any(not e.get("vat_rate") for e in vat_entries):
    return UNKNOWN_VAT
  if len(vat_entries) == 1:
    return treatment_for_rate(_num(vat_entries[0]["vat_rate"])) or UNKNOWN_VAT
  return "+".join(sorted(f"{e['account']}@{_js_number_text(e['vat_rate'])}" for e in vat_entries))


def has_unknown_vat(template: Mapping[str, Any]) -> bool:
  """hasUnknownVat: whether a template's moms is unknown: its bookings carried moms that is no one Swedish rate of the
  net. It books no moms of its own, and never without a review (13 kap. 6 § ML 2023:200)."""
  return learned_moms(template) == UNKNOWN_VAT


def reviews_unknown_vat(template: Mapping[str, Any], vat_registered: bool | None) -> bool:
  """reviewsUnknownVat: whether a template's unknown moms must be stated before it books: for every company that books
  moms (one known not to be VAT-registered books the gross without a moms line)."""
  return has_unknown_vat(template) and not is_not_vat_registered(vat_registered)


def _contradicts_learned_moms(template: Mapping[str, Any], booked: str, vat_registered: bool | None) -> bool:
  """Whether moms booked contradicts the moms a template replays (another learned_moms value). A booking without moms
  says nothing against moms at a rate unless the company is known to be VAT-registered, and nothing against unknown
  moms for a company known not to be."""
  held = learned_moms(template)
  if booked == held:
    return False
  if booked != "none":
    return True
  # A pattern's several moms lines read as account@rate pairs, each rated.
  held_at_rates = is_rate_bearing(held) or "@" in held
  if is_not_vat_registered(vat_registered):
    return not (held_at_rates or held == UNKNOWN_VAT)
  return not (held_at_rates and vat_registered is not True)


def learns_other_moms(existing: Mapping[str, Any], params: "TemplateUpsertParams") -> bool:
  """learnsOtherMoms: whether a booking on a template's own accounts books other moms than the template replays: the
  person correcting it, as another account is. A booking whose moms are the template's own (moms_as_template) is no
  correction."""
  if params.moms_as_template:
    return False
  booked = learned_moms({"vat_treatment": params.vat_treatment, "line_pattern": params.line_pattern})
  return _contradicts_learned_moms(existing, booked, params.vat_registered)


def _json_value(value: Any) -> Any:
  """A value as the JSON number/array/object supabase-js serialized (Decimals as their double)."""
  if isinstance(value, Mapping):
    return {k: _json_value(v) for k, v in value.items()}
  if isinstance(value, list | tuple):
    return [_json_value(v) for v in value]
  if isinstance(value, bool) or value is None or isinstance(value, str | int | float):
    return value
  return to_double(value)


def _jsonb(value: Any) -> str:
  return js_stringify(_json_value(value))


_UNSET: Any = object()


async def _attempt(session: AsyncSession, sql: str, params: dict[str, Any]) -> SQLAlchemyError | None:
  """A write in its own savepoint: the driver error (supabase-js's `error`), or None."""
  try:
    async with session.begin_nested():
      await session.execute(text(sql), params)
  except SQLAlchemyError as e:
    return e
  return None


def _log_write_error(message: str, log_context: dict[str, Any], error: SQLAlchemyError) -> None:
  log.error(message, **log_context, error=pg_error_message(error))  # type: ignore[arg-type]


async def _write(session: AsyncSession, sql: str, params: dict[str, Any], message: str, log_context: dict[str, Any]) -> bool:
  error = await _attempt(session, sql, params)
  if error is not None:
    _log_write_error(message, log_context, error)
    return False
  return True


async def insert_or_update_template(
  session: AsyncSession,
  company_id: UUID | str,
  params: TemplateUpsertParams,
  existing_template: dict[str, Any] | None = _UNSET,
  money_ledgers: Sequence[str] = (),
) -> bool:
  """Low-level insert-or-update for a counterparty template.

  - existing_template omitted -> DB lookup by (company_id, counterparty_name), then alias
  - existing_template None -> skip lookup (batch mode: the caller knows none exists)
  - existing_template a row -> used directly (batch mode: pre-fetched)

  Re-approval accumulates occurrence_count and recalculates confidence from the total. A correction (other accounts,
  or other moms: learns_other_moms) uses the params' occurrence_count/confidence and updates accounts and moms; a
  "correction" whose settlement direction opposes the
  existing template's is skipped (never flips the learned accounts). Both use resolve_source. Returns True when a row
  was actually written; write failures are logged.
  """
  existing = await find_template_by_key(session, company_id, params.counterparty_name) if existing_template is _UNSET else existing_template

  log_context = {"companyId": str(company_id), "counterpartyName": params.counterparty_name, "source": params.source}
  new_dims = params.default_dimensions if _has_codes(params.default_dimensions) else None

  if existing:
    is_correction = not same_pair_but_bank_ledger(existing, params.debit_account, params.credit_account, money_ledgers) or learns_other_moms(existing, params)

    # Merge aliases (deduplicated)
    merged_aliases = list(existing.get("counterparty_aliases") or [])
    for alias in params.aliases:
      if alias not in merged_aliases:
        merged_aliases.append(alias)

    new_source = resolve_source(existing["source"], params.source)

    if is_correction:
      # For multi-line templates the legacy fields can both be settlement-ish (direction 'unknown'); fall back to the
      # pattern's business sides so the opposite-direction guard still holds.
      existing_direction = legacy_template_direction(existing["debit_account"], existing["credit_account"])
      if existing_direction == "unknown" and existing.get("line_pattern"):
        existing_direction = pattern_direction(existing["line_pattern"])
      incoming_direction = legacy_template_direction(params.debit_account, params.credit_account)
      if existing_direction != "unknown" and incoming_direction != "unknown" and existing_direction != incoming_direction:
        return False

      values: dict[str, Any] = {
        "debit_account": params.debit_account,
        "credit_account": params.credit_account,
        # The booking's own moms, none included: None means the corrected pair books no moms. Falling back to the old
        # value kept 25 % on a pair moved from a cost to 1630 or 2440 (crm#1275).
        "vat_treatment": params.vat_treatment,
        "vat_account": params.vat_account,
        "category": params.category or existing.get("category"),
        "occurrence_count": params.occurrence_count,
        "confidence": from_double(to_double(params.confidence)),
        "last_seen_date": params.last_seen_date,
        "source": new_source,
        "counterparty_aliases": merged_aliases,
        # Rules ladder: a changed proposal is a correction the Regler page shows next to the hit count.
        "corrections": (existing.get("corrections") or 0) + 1,
        # A booking that teaches a pair (no pattern) replaces a pattern too: kept, the pattern went on replaying the
        # accounts and moms the booking had just corrected.
        "line_pattern": params.line_pattern if params.line_pattern_set else None,
      }
      message = "counterparty template correction failed"
    else:
      # Re-approval: accumulate count, recalculate confidence from total
      new_count = existing["occurrence_count"] + params.occurrence_count
      values = {
        "occurrence_count": new_count,
        "confidence": calculate_confidence(new_count),
        "last_seen_date": params.last_seen_date,
        "source": new_source,
        "counterparty_aliases": merged_aliases,
        "category": params.category or existing.get("category"),
      }
      if params.line_pattern_set:
        values["line_pattern"] = params.line_pattern
      # The moms fields travel with a pattern they describe; a pair replays its field, so a re-approval never writes it.
      if params.line_pattern_set and params.line_pattern:
        values["vat_treatment"] = params.vat_treatment
        values["vat_account"] = params.vat_account
      message = "counterparty template re-approval failed"
    if new_dims is not None:
      values["default_dimensions"] = new_dims
    return await _write(session, *_update_sql(values, existing["id"], company_id), message, log_context)

  values = {
    "company_id": company_id,
    "counterparty_name": params.counterparty_name,
    "counterparty_aliases": params.aliases,
    "debit_account": params.debit_account,
    "credit_account": params.credit_account,
    "vat_treatment": params.vat_treatment,
    "vat_account": params.vat_account,
    "category": params.category,
    "line_pattern": params.line_pattern if params.line_pattern_set else None,
    "default_dimensions": params.default_dimensions if params.default_dimensions is not None else {},
    "occurrence_count": params.occurrence_count,
    "confidence": from_double(to_double(params.confidence)),
    "last_seen_date": params.last_seen_date,
    "source": params.source,
  }
  columns = list(values)
  sql = f"INSERT INTO categorization_templates ({', '.join(columns)}) VALUES ({', '.join(_placeholder(c) for c in columns)})"
  error = await _attempt(session, sql, _bind(values))
  if error is not None:
    # 23505 on (company_id, counterparty_name): a parallel booking of the same counterpart inserted it between the
    # lookup above and this insert. The row is there now, so this approval counts on it like any re-approval.
    if sqlstate(error) == "23505":
      raced = await find_template_by_key(session, company_id, params.counterparty_name)
      if raced is not None:
        return await insert_or_update_template(session, company_id, params, raced, money_ledgers)
    _log_write_error("counterparty template insert failed", log_context, error)
    return False
  return True


_CASTS = {
  "line_pattern": "CAST(:line_pattern AS jsonb)",
  "default_dimensions": "CAST(:default_dimensions AS jsonb)",
  "last_seen_date": "CAST(CAST(:last_seen_date AS text) AS date)",
  "counterparty_aliases": "CAST(:counterparty_aliases AS text[])",
}


def _placeholder(column: str) -> str:
  return _CASTS.get(column, f":{column}")


def _bind(values: dict[str, Any]) -> dict[str, Any]:
  out = dict(values)
  for key in ("line_pattern", "default_dimensions"):
    if key in out and out[key] is not None:
      out[key] = _jsonb(out[key])
  return out


def _update_sql(values: dict[str, Any], template_id: Any, company_id: UUID | str) -> tuple[str, dict[str, Any]]:
  # Company-scoped like Accounted's RLS-guarded `.eq('id', ...)` update: a foreign or stale row matches nothing. Raw
  # text() SQL skips the CompanyScoped do_orm_execute hook, so the filter is spelled out here.
  sets = ", ".join(f"{c} = {_placeholder(c)}" for c in values)
  sql = f"UPDATE categorization_templates SET {sets} WHERE id = CAST(:template_id AS uuid) AND company_id = :c"
  return sql, {**_bind(values), "template_id": str(template_id), "c": company_id}


async def _booked_on_template(session: AsyncSession, company_id: UUID | str, template_id: str) -> dict[str, Any] | None:
  """The template a booking named by id, for alias learning: active and of the company, or None (a failed read, an
  id Postgres cannot read as a uuid included, reads as no row)."""
  if not _is_uuid(template_id):
    return None
  return await _select_one(
    session,
    "SELECT * FROM categorization_templates WHERE id = CAST(:id AS uuid) AND company_id = :c AND is_active = true",
    {"id": template_id, "c": company_id},
  )


async def upsert_counterparty_template(
  session: AsyncSession,
  company_id: UUID | str,
  transaction: Mapping[str, Any],
  mapping_result: Mapping[str, Any],
  source: CategorizationTemplateSource,
  *,
  booked_on_template_id: str | None = None,
  vat_registered: bool | None = None,
) -> None:
  """Upsert a counterparty template from a categorization result (insert_or_update_template for one transaction).

  A row booked on a counterpart template (`booked_on_template_id`, the categorize doors' counterparty_template_id)
  whose own key no template holds teaches that template its text (accounted#36): the row's normalized key joins the
  template's aliases, so the next row with that text is the same name. Only a booking that took the template's own
  accounts teaches it. `vat_registered`: company_settings.vat_registered as the booking read it."""
  # Mirrored refund/repayment bookings are never learned: they would flip the template's accounts.
  if mapping_result.get("direction_mismatch"):
    return

  # A payment to Skatteverket is booked on the skattekonto by rule, never by habit (crm#1275).
  if is_skatteverket_payment(transaction):
    return

  # A learned pair keeps only 'reverse_charge' and replays it as EU services at 25 %. A purchase that replay would book
  # with another basis (4531 for a supplier outside the EU) would come back in the wrong ruta, so it teaches nothing
  # (crm#1028). A booking with no basis pair at all had a cost account that reports ruta 20-24 itself, and is learned.
  vat_lines = mapping_result.get("vat_lines") or []
  booked_vat = _detect_vat_treatment(vat_lines, _abs_sek_amount(transaction))
  booked_basis = _rc_basis_key(vat_lines)
  unreplayable_basis = booked_vat == "reverse_charge" and booked_basis != "" and booked_basis != _rc_basis_key(_learned_reverse_charge_lines(100))

  # Learning and lookup derive the key from the same string (the immutable bank original).
  raw_name = _raw_name(transaction)
  # A line that names no one teaches nothing about a counterparty.
  if not raw_name or not names_counterparty(raw_name):
    return

  normalized = normalize_counterparty_name(raw_name)
  if not normalized or _utf16_len(normalized) < 2:
    return

  category = transaction.get("category") if transaction.get("category") != "uncategorized" else None

  # A card row's booking is learned with the bank placeholder on its bank leg (learnable_bank_pair), so it replays as
  # the bank on a bank row and as the card's ledger on the card's next row.
  amount = to_double(transaction["amount"])
  learned = learnable_bank_pair(mapping_result, amount)
  booked_bank_leg = mapping_result["credit_account"] if amount < 0 else mapping_result["debit_account"]
  money_ledgers = [] if learned is mapping_result or not is_card_ledger_account(booked_bank_leg) else [booked_bank_leg]

  existing = await find_template_by_key(session, company_id, normalized)
  aliases = [raw_name.lower()]
  # A row whose only difference is its glued billing reference is the same counterpart (crm#1552).
  if existing is None and _carries_glued_reference(raw_name):
    existing = await _find_template_by_reference_free_key(session, company_id, reference_free_key(raw_name))
    if existing is not None:
      aliases.insert(0, normalized)
  if unreplayable_basis:
    # The booking teaches no pair, but it says a habit without reverse charge is wrong: one occurrence comes off, as a
    # reversal takes one.
    if existing is not None and _rejected_by_unlearnable_reverse_charge(existing):
      await _take_occurrence_back(session, company_id, existing)
    return
  if existing is None and booked_on_template_id:
    chosen = await _booked_on_template(session, company_id, booked_on_template_id)
    if chosen is not None and same_pair_but_bank_ledger(chosen, learned["debit_account"], learned["credit_account"], money_ledgers):
      existing = chosen
      aliases.insert(0, normalized)

  await insert_or_update_template(
    session,
    company_id,
    TemplateUpsertParams(
      counterparty_name=normalized,
      aliases=aliases,
      debit_account=learned["debit_account"],
      credit_account=learned["credit_account"],
      vat_treatment=booked_vat,
      vat_account=(vat_lines[0]["account_number"] if vat_lines else None) or None,
      category=category,
      occurrence_count=1,
      confidence=calculate_confidence(1),
      last_seen_date=transaction.get("date"),
      source=source,
      # The bag the booking actually carried; empty bags never erase a learned one.
      default_dimensions=mapping_result.get("dimensions"),
      vat_registered=vat_registered,
      # Booked on this template: the lines are its replay, moms included.
      moms_as_template=existing is not None and booked_on_template_id is not None and str(existing["id"]) == str(booked_on_template_id),
    ),
    existing,
    money_ledgers,
  )


def _rejected_by_unlearnable_reverse_charge(existing: Mapping[str, Any]) -> bool:
  """Whether a reverse-charge purchase the pair cannot replay rejects the template: an active single-pair expense
  habit that books no reverse charge. A rule set to book on its own ('auto') or a pattern template is left alone."""
  if not existing.get("is_active") or existing.get("mode") == "auto":
    return False
  if existing.get("line_pattern"):
    return False
  if legacy_template_direction(existing["debit_account"], existing["credit_account"]) != "expense":
    return False
  return moms_kind_of_treatment(existing.get("vat_treatment")) != "reverse_charge"


type UnlearnOutcome = Literal["decremented", "deactivated"]


async def unlearn_counterparty_template(
  session: AsyncSession,
  company_id: UUID | str,
  transaction: Mapping[str, Any],
  lines: Sequence[Mapping[str, Any]],
  vat_registered: bool | None = None,
) -> UnlearnOutcome | None:
  """Take back what a bank booking taught when its verifikat is reversed (handlers/unlearn-on-reversal.ts): one
  occurrence comes off; a template left with none is switched off, the same write as "Ta bort mall" (crm#1275). Only
  a template whose pair the verifikat carries, with moms it does not contradict, is touched; a rule set to book on its
  own ('auto') is left alone. `vat_registered`: company_settings.vat_registered, as learning reads it."""
  raw_name = _raw_name(transaction)
  if not raw_name or not names_counterparty(raw_name):
    return None
  normalized = normalize_counterparty_name(raw_name)
  if not normalized or _utf16_len(normalized) < 2:
    return None

  template = await find_template_by_key(session, company_id, normalized)
  if template is None or not template.get("is_active") or template.get("mode") == "auto":
    return None
  if not _verifikat_carries_pair(template, lines):
    return None
  # A verifikat whose moms the template has since been corrected away from is not what it holds now. A pattern books
  # its moms from its own lines, which a pair's verifikat does not repeat, so its moms is not compared.
  is_pattern = bool(template.get("line_pattern"))
  if not is_pattern and _contradicts_learned_moms(template, _verifikat_moms(template, lines), vat_registered):
    return None
  return await _take_occurrence_back(session, company_id, template)


def _js_line_number(value: Any) -> float:
  """`Number(x) || 0` of a line amount (a number or numeric text)."""
  if value is None:
    return 0.0
  if isinstance(value, str):
    try:
      n = float(value.strip() or "0")
    except ValueError:
      return 0.0
  else:
    n = to_double(value)
  return 0.0 if math.isnan(n) else n


def _verifikat_moms(template: Mapping[str, Any], lines: Sequence[Mapping[str, Any]]) -> str:
  """The moms a posted verifikat carried, as learning reads it (learned_moms): any fiktiv-moms account is reverse
  charge, else its moms lines off the template's own accounts read against its gross, the larger side of its lines
  off 26xx (the bank leg of a bank booking)."""
  moms_lines = [l for l in lines if l["account_number"] != template["debit_account"] and l["account_number"] != template["credit_account"]]
  if any(l["account_number"] in _REVERSE_CHARGE_VAT_ACCOUNTS for l in moms_lines):
    return "reverse_charge"
  debit = 0.0
  credit = 0.0
  for line in lines:
    if line["account_number"].startswith("26"):
      continue
    debit += _js_line_number(line.get("debit_amount"))
    credit += _js_line_number(line.get("credit_amount"))
  return _detect_vat_treatment(moms_lines, max(round_ore_double(debit), round_ore_double(credit))) or "none"


async def _take_occurrence_back(session: AsyncSession, company_id: UUID | str, template: Mapping[str, Any]) -> UnlearnOutcome | None:
  """One occurrence of a template comes off; a template left with none is switched off."""
  remaining = int(_js_line_number(template.get("occurrence_count"))) - 1
  outcome: UnlearnOutcome = "decremented" if remaining >= 1 else "deactivated"
  values: dict[str, Any] = {"occurrence_count": remaining, "confidence": calculate_confidence(remaining)} if outcome == "decremented" else {"is_active": False}
  error = await _attempt(session, *_update_sql(values, template["id"], company_id))
  if error is not None:
    log.error("counterparty template unlearn failed", companyId=str(company_id), templateId=str(template["id"]), error=pg_error_message(error))  # type: ignore[arg-type]
    return None
  return outcome


def _verifikat_carries_pair(template: Mapping[str, Any], lines: Sequence[Mapping[str, Any]]) -> bool:
  """Whether a verifikat books the template's pair the way a booking that taught it would: the business leg on its
  side (the bank leg may sit on any of the company's ledgers). A pair of unknown direction must appear as stored."""

  def debited(account: str) -> bool:
    return any(l["account_number"] == account and _js_line_number(l.get("debit_amount")) > 0 for l in lines)

  def credited(account: str) -> bool:
    return any(l["account_number"] == account and _js_line_number(l.get("credit_amount")) > 0 for l in lines)

  direction = legacy_template_direction(template["debit_account"], template["credit_account"])
  if direction == "expense":
    return debited(template["debit_account"])
  if direction == "income":
    return credited(template["credit_account"])
  return debited(template["debit_account"]) and credited(template["credit_account"])


def _is_input_vat_account(account: str) -> bool:
  """Ingående moms, which names no rate: a purchase's moms account (264x) other than the fiktiv-moms ones."""
  return vat_account_nature(account) == "expense" and account not in _REVERSE_CHARGE_VAT_ACCOUNTS


def _detect_vat_treatment(lines: Sequence[Mapping[str, Any]], abs_gross: float) -> str | None:
  """The moms a booking carried, read off its lines against the payment (`abs_gross`, in SEK as the lines are): what
  a learned template stores and what learning compares (learns_other_moms). reverse_charge for fiktiv ingående moms
  on 2645; a rate when the moms is that rate of the net within rounding (rate_of_stated_vat), on ingående moms (264x)
  or on utgående moms accounts of that rate; unknown (UNKNOWN_VAT) for moms of no one rate of the net, ingående and
  utgående moms in one booking, or utgående moms of two rates; None for no moms. The rate is read off the amounts,
  never off a line's text."""
  if any(l["account_number"] == "2645" for l in lines):
    return "reverse_charge"

  vat = 0.0
  has_input = False
  output_rates: list[str] = []
  for line in lines:
    output = output_vat_treatment_of_account(line["account_number"])
    if output:
      if output not in output_rates:
        output_rates.append(output)
    elif _is_input_vat_account(line["account_number"]):
      has_input = True
    else:
      continue
    # Netted across the moms lines: a line taking back part of another leaves only what was booked.
    vat += _js_line_number(line.get("debit_amount")) - _js_line_number(line.get("credit_amount"))
  vat = round_ore_double(abs(vat))
  if vat == 0:
    return None
  if len(output_rates) > 1 or (has_input and output_rates):
    return UNKNOWN_VAT

  rate = rate_of_stated_vat(vat, round_ore_double(abs_gross - vat))
  treatment = None if rate is None else treatment_for_rate(rate)
  if not treatment:
    return UNKNOWN_VAT
  named = output_rates[0] if output_rates else None
  return UNKNOWN_VAT if named and named != treatment else treatment


# ── SIE Voucher Template Population ──────────────────────────

SIE_SKIP_DESCRIPTIONS: frozenset[str] = frozenset(
  {
    "lön",
    "löner",
    "löneutbetalning",
    "arbetsgivaravgifter",
    "semesterlöneskuld",
    "preliminärskatt",
    "momsredovisning",
    "moms",
    "bokslutsdisposition",
    "bokslut",
    "bokslutstransaktion",
    "årsbokslut",
    "avskrivning",
    "avskrivningar",
    "periodisering",
    "upplupna",
    "förutbetalda",
    "skatteberäkning",
    "skattebetalning",
    "resultatdisposition",
    "årets resultat",
    "omföring",
    "intern omföring",
    "korrigering",
    "rättelse",
    "avslut",
    "öppningsbalans",
    "ub",
    "ib",
  }
)


def _is_rounding_account(account: str) -> bool:
  """Rounding account: excluded from pattern extraction."""
  return account == "3740"


def _is_tax_account(account: str) -> bool:
  """Tax/duty accounts in the 24xx range (except 2440 = AP settlement)."""
  return account.startswith("24") and account != "2440"


def _is_vat_account(account: str) -> bool:
  """A known 26xx VAT account."""
  return account.startswith("26") and account in VAT_ACCOUNT_TREATMENT


def _vat_treatment_to_rate(treatment: str) -> float:
  return {"standard_25": 0.25, "reduced_12": 0.12, "reduced_6": 0.06}.get(treatment, 0.0)


@dataclass(slots=True)
class _VoucherLinePattern:
  entries: list[dict[str, Any]]
  settlement_account: str
  settlement_side: Literal["debit", "credit"]
  has_reverse_charge: bool
  # The voucher's fiktiv-moms accounts, sorted and joined; '' for none.
  fiktiv_moms: str
  # The voucher's moms lines as account@rate ('unknown' for a rate that could not be read), sorted and joined.
  vat_key: str


def _extract_voucher_line_pattern(lines: Sequence[Mapping[str, Any]]) -> _VoucherLinePattern | None:
  """A line pattern from one SIE voucher, or None when the voucher can't be represented as one."""
  settlement: list[Mapping[str, Any]] = []
  vat: list[Mapping[str, Any]] = []
  business: list[Mapping[str, Any]] = []
  fiktiv_moms: set[str] = set()

  for line in lines:
    account = line["account"]
    if is_settlement_account(account):
      settlement.append(line)
    elif _is_rounding_account(account):
      continue  # rounding artifacts
    elif account in _REVERSE_CHARGE_VAT_ACCOUNTS:
      # Fiktiv moms nets to zero inside the voucher: it must not shrink the business ratio base; only remember which
      # accounts it was on.
      fiktiv_moms.add(account)
      continue
    elif _is_vat_account(account):
      vat.append(line)
    else:
      business.append(line)

  # Need at least 1 business account and 1 settlement account
  if not business or not settlement:
    return None
  # Too many distinct accounts: likely a complex/manual entry
  if len({b["account"] for b in business}) > 5:
    return None

  settlement_total = 0.0
  for s in settlement:
    settlement_total += abs(_num(s["amount"]))
  if settlement_total == 0:
    return None

  vat_total = 0.0
  for v in vat:
    vat_total += abs(_num(v["amount"]))
  non_vat_total = settlement_total - vat_total
  if non_vat_total <= 0:
    return None

  # Settlement side from the first settlement line
  settlement_side: Literal["debit", "credit"] = "debit" if _num(settlement[0]["amount"]) >= 0 else "credit"

  entries: list[dict[str, Any]] = []

  # VAT lines: store vat_rate, not ratio. A line whose rate cannot be read keeps no vat_rate: unknown moms
  # (learned_moms), never dropped and never a rate by default. 2641 (debiterad ingående moms) is rate-agnostic in BAS:
  # its lines are one moms, summed, and the rate is read off the voucher's own amounts (rate_of_stated_vat), the rate a
  # replay books on the whole payment. Beside another moms account the base of each is unknowable. Every other moms
  # account names its rate.
  rate_agnostic = "2641"
  input_vat = [v for v in vat if v["account"] == rate_agnostic]
  input_vat_net = round_ore_double(sum((_num(v["amount"]) for v in input_vat), 0.0))
  input_vat_rate = rate_of_stated_vat(abs(input_vat_net), non_vat_total) if len(input_vat) == len(vat) else None
  moms_lines: list[Mapping[str, Any]] = [
    *([{"account": rate_agnostic, "amount": input_vat_net}] if input_vat and input_vat_net != 0 else []),
    *(v for v in vat if v["account"] != rate_agnostic),
  ]
  for v in moms_lines:
    amount = _num(v["amount"])
    rate: float | None
    if v["account"] == rate_agnostic:
      rate = input_vat_rate
    else:
      rate = _vat_treatment_to_rate(VAT_ACCOUNT_TREATMENT[v["account"]])
      if rate == 0:
        continue
    vat_entry: dict[str, Any] = {"account": v["account"], "type": "vat", "side": "debit" if amount >= 0 else "credit"}
    if rate is not None:
      vat_entry["vat_rate"] = rate
    entries.append(vat_entry)

  # Business/tax lines: ratio against non_vat_total
  for b in business:
    amount = _num(b["amount"])
    ratio = abs(amount) / non_vat_total
    entry: dict[str, Any] = {
      "account": b["account"],
      "type": "tax" if _is_tax_account(b["account"]) else "business",
      "side": "debit" if amount >= 0 else "credit",
      "ratio": js_math_round(ratio * 10000) / 10000,
    }
    # Dimensions PR7: carry the source line's bag so SIE-learned templates keep tagging like the history did.
    if _has_codes(b.get("dimensions")):
      entry["dimensions"] = b["dimensions"]
    entries.append(entry)

  vat_key = "+".join(
    _js_sorted(f"{e['account']}@{_js_number_text(e['vat_rate']) if e.get('vat_rate') is not None else UNKNOWN_VAT}" for e in entries if e["type"] == "vat")
  )
  return _VoucherLinePattern(entries, settlement[0]["account"], settlement_side, len(fiktiv_moms) > 0, ",".join(_js_sorted(fiktiv_moms)), vat_key)


def _js_sorted(values: Any) -> list[str]:
  """`[...values].sort()`: by UTF-16 code units."""
  return sorted(values, key=lambda a: a.encode("utf-16-be", "surrogatepass"))


# The amount a replay is simulated on (_replayed_fiktiv_moms_key): large enough that no ratio rounds away.
REPLAY_PROBE_AMOUNT = 10000


def _replayed_fiktiv_moms_key(entries: Sequence[Mapping[str, Any]], settlement_side: Literal["debit", "credit"]) -> str | None:
  """The fiktiv-moms accounts a learned shape books when it is replayed, sorted and joined, '' when it books none. A
  simple shape replays the legacy set, and only on a purchase without a deductible moms line beside it; a line
  pattern replays its basis pair's set, none without a pair. Both settled on their cost lines as the booking door
  settles them (reverse_charge_purchases_on) with no momskod known. None when the replay would book the purchase's
  basis twice: a cost line on an import account (4545-4547, ruta 50) beside a reverse-charge basis pair."""
  if _is_simple_shape(entries):
    business = next((e for e in entries if e.get("type") == "business"), None)
    # A business line on the credit side is a sale or a credit note, and so is a template whose settlement is
    # debited: the simple builder books reverse charge on neither sign of them.
    if business is None or business.get("side") != "debit" or settlement_side != "credit" or any(e.get("type") == "vat" for e in entries):
      return ""
    purchase: dict[str, Any] = {"base": REPLAY_PROBE_AMOUNT, "rate": resolve_reverse_charge_rate({}), "kind": DEFAULT_REVERSE_CHARGE_KIND}
    cost_lines = [{"account": business["account"], "amount": REPLAY_PROBE_AMOUNT}]
  else:
    # As _build_multi_line_mapping_result shares a payment with no moms line.
    plan = pattern_replay_plan(entries)
    if not plan.rc_pair:
      return ""
    cost_lines = [
      {"account": e["account"], "amount": round_ore_double(REPLAY_PROBE_AMOUNT * (_ratio(e) or 0) * plan.ratio_scale)}
      for e in plan.entries
      if e.get("type") == "business" and e.get("side") == plan.rc_pair.basis.get("side") and (_ratio(e) or 0) > 0
    ]
    purchase = {"base": REPLAY_PROBE_AMOUNT, "rate": plan.rc_pair.rate, "kind": plan.rc_pair.kind}
  if any(is_import_basis_account(line["account"]) for line in cost_lines):
    return None
  accounts: dict[str, None] = {}
  for p in reverse_charge_purchases_on(purchase, cost_lines, {}):
    for line in generate_reverse_charge_purchase_lines(base=p["base"], kind=p["kind"], rate=p.get("rate"), basis_base=p.get("basis_base")):
      if line["account_number"] in _REVERSE_CHARGE_VAT_ACCOUNTS:
        accounts[line["account_number"]] = None
  return ",".join(_js_sorted(accounts))


def _repeats_account(entries: Sequence[Mapping[str, Any]]) -> bool:
  """Whether an account occurs on more than one of the entries."""
  return len({e["account"] for e in entries}) != len(entries)


def _is_simple_shape(entries: Sequence[Mapping[str, Any]]) -> bool:
  """A shape the simple builder books from the legacy fields: one business line, at most one VAT line, no tax line.
  Any other is stored as a line_pattern."""
  business = 0
  vat = 0
  for e in entries:
    if e.get("type") == "tax":
      return False
    if e.get("type") == "business":
      business += 1
    if e.get("type") == "vat":
      vat += 1
  return business == 1 and vat <= 1


@dataclass(slots=True)
class _MultiLinePatternCount:
  account_set: str
  voucher_patterns: list[_VoucherLinePattern]
  count: int
  latest_date: date


@dataclass(slots=True)
class _CounterpartyGroup:
  normalized_name: str
  aliases: dict[str, None]
  patterns: dict[str, _MultiLinePatternCount]
  total_count: int


def _normalize_ratios(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """Normalize the non-VAT ratios of a line pattern to sum to exactly 1.0 (the remainder on the largest entry)."""
  ratio_entries = [e for e in entries if "ratio" in e]
  if not ratio_entries:
    return entries

  ratio_sum = 0.0
  for e in ratio_entries:
    ratio_sum += _num(e.get("ratio"))
  if ratio_sum == 0:
    return entries

  result = [dict(e) if "ratio" not in e else {**e, "ratio": js_math_round((_num(e["ratio"]) / ratio_sum) * 10000) / 10000} for e in entries]

  normalized_ratio_entries = [e for e in result if "ratio" in e]
  new_sum = 0.0
  for e in normalized_ratio_entries:
    new_sum += _num(e.get("ratio"))
  diff = js_math_round((1.0 - new_sum) * 10000) / 10000
  if diff != 0 and normalized_ratio_entries:
    largest = normalized_ratio_entries[0]
    for b in normalized_ratio_entries[1:]:
      largest = largest if _num(largest.get("ratio")) >= _num(b.get("ratio")) else b
    largest["ratio"] = js_math_round((_num(largest.get("ratio")) + diff) * 10000) / 10000
  return result


def _average_line_patterns(voucher_patterns: list[_VoucherLinePattern]) -> list[dict[str, Any]]:
  """Average the line patterns of several vouchers into one normalized pattern. A dimensions bag survives only when
  EVERY occurrence of the account carries the identical bag."""
  if not voucher_patterns:
    return []
  if len(voucher_patterns) == 1:
    return _normalize_ratios(voucher_patterns[0].entries)

  account_map: dict[str, dict[str, Any]] = {}
  for vp in voucher_patterns:
    for entry in _normalize_ratios(vp.entries):
      existing = account_map.get(entry["account"])
      if existing is None:
        account_map[entry["account"]] = {
          "type": entry["type"],
          "side": entry["side"],
          "ratios": [entry["ratio"]] if "ratio" in entry else [],
          "vat_rate": entry.get("vat_rate"),
          "dimensions": entry.get("dimensions"),
          "dimensions_consistent": True,
        }
      else:
        if "ratio" in entry:
          existing["ratios"].append(entry["ratio"])
        bag_key = dimensions.dimensions_bag_key
        if existing["dimensions_consistent"] and bag_key(existing["dimensions"]) != bag_key(entry.get("dimensions")):
          existing["dimensions_consistent"] = False
          existing["dimensions"] = None

  entries: list[dict[str, Any]] = []
  for account, data in account_map.items():
    entry = {"account": account, "type": data["type"], "side": data["side"]}
    if data["vat_rate"] is not None:
      entry["vat_rate"] = data["vat_rate"]
    if data["ratios"]:
      total = 0.0
      for r in data["ratios"]:
        total += _num(r)
      entry["ratio"] = js_math_round((total / len(data["ratios"])) * 10000) / 10000
    if data["dimensions_consistent"] and _has_codes(data["dimensions"]):
      entry["dimensions"] = data["dimensions"]
    entries.append(entry)

  return _normalize_ratios(entries)


def _template_fields_from_voucher_patterns(voucher_patterns: list[_VoucherLinePattern]) -> dict[str, Any] | None:
  """templateFieldsFromVoucherPatterns: the template fields a group of same-shaped verifikat teaches (debit_account,
  credit_account, vat_treatment, vat_account, line_pattern): the averaged line pattern, and the legacy fields the
  simple builder reads. A simple shape is stored on the legacy fields alone; any other keeps its line_pattern. The
  settlement leg is the first verifikat's. None when the replay of what it teaches would book its fiktiv moms on other
  accounts (#997), would book a basis twice, or (a line pattern with a basis pair) books a basis or offset account
  twice in one voucher. One rule for the SIE learner and the bank-link learner (link-learning.ts)."""
  avg_pattern = _average_line_patterns(voucher_patterns)

  settlement_account = voucher_patterns[0].settlement_account
  settlement_side = voucher_patterns[0].settlement_side
  rc_pair = None if _is_simple_shape(avg_pattern) else pattern_replay_plan(avg_pattern).rc_pair
  if rc_pair is not None or any(vp.fiktiv_moms != "" for vp in voucher_patterns):
    replayed = _replayed_fiktiv_moms_key(avg_pattern, settlement_side)

    def is_pair_leg(account: str) -> bool:
      return (
        reverse_charge_kind_for_basis_account(account) is not None
        or (rc_pair is not None and account == rc_pair.basis["account"])
        or (rc_pair is not None and account == rc_pair.offset["account"])
      )

    if replayed is None or any(
      vp.fiktiv_moms != replayed or (rc_pair is not None and _repeats_account([e for e in vp.entries if is_pair_leg(e["account"])])) for vp in voucher_patterns
    ):
      return None

  business_entries = [e for e in avg_pattern if e["type"] == "business"]
  vat_entries = [e for e in avg_pattern if e["type"] == "vat"]
  is_simple = _is_simple_shape(avg_pattern)

  # Primary business account (largest ratio; a stable descending sort)
  business_entries.sort(key=lambda e: -_num(e.get("ratio")))
  primary_business = business_entries[0] if business_entries else None

  if settlement_side == "debit":
    debit_account = settlement_account
    credit_account = primary_business["account"] if primary_business is not None else settlement_account
  else:
    debit_account = primary_business["account"] if primary_business is not None else settlement_account
    credit_account = settlement_account

  # VAT info from the first VAT entry. The learned rate is authoritative (for 2641 it was inferred from the voucher
  # amounts). A moms line whose rate could not be read makes the template's moms unknown.
  first_vat = vat_entries[0] if vat_entries else None
  vat_account = first_vat["account"] if first_vat is not None else None
  vat_treatment: str | None
  if any(e.get("vat_rate") is None for e in vat_entries):
    vat_treatment = UNKNOWN_VAT
  elif first_vat is not None and first_vat.get("vat_rate") is not None:
    vat_treatment = treatment_for_rate(_num(first_vat["vat_rate"]))
  else:
    vat_treatment = None

  # Reverse-charge counterparty (fiktiv moms in every source voucher, no deductible VAT): the simple builder
  # regenerates the RC legs from the treatment, so record it on the legacy fields.
  if is_simple and not vat_account and all(vp.has_reverse_charge for vp in voucher_patterns):
    vat_treatment = "reverse_charge"
    vat_account = "2645"

  return {
    "debit_account": debit_account,
    "credit_account": credit_account,
    "vat_treatment": vat_treatment,
    "vat_account": vat_account,
    "line_pattern": None if is_simple else avg_pattern,
  }


def _pattern_account_set(entries: Sequence[Mapping[str, Any]]) -> str:
  """The SIE learner's group key: the pattern's accounts, sorted and joined."""
  return "+".join(_js_sorted(e["account"] for e in entries))


def verifikat_template_shape(lines: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
  """verifikatTemplateShape: what one posted verifikat teaches as a counterparty template, read the way the SIE
  learner reads an imported voucher: its template fields (_template_fields_from_voucher_patterns) plus `account_set`,
  the shape's account key. `lines` ({account, amount, dimensions?}) are signed like SIE amounts (debit positive).
  None when the verifikat cannot be a pattern or when its replay would book its fiktiv moms on other accounts."""
  pattern = _extract_voucher_line_pattern(lines)
  if pattern is None:
    return None
  fields = _template_fields_from_voucher_patterns([pattern])
  if fields is None:
    return None
  return {"account_set": _pattern_account_set(pattern.entries), **fields}


def template_account_set(template: Mapping[str, Any]) -> str:
  """templateAccountSet: a stored template's shape key in verifikat_template_shape's terms: its line pattern's
  accounts, or for a simple template its business leg and its VAT account. Reverse-charge VAT accounts are left out on
  both sides."""
  pattern = template.get("line_pattern")
  if pattern:
    return _pattern_account_set(pattern)
  accounts = [a for a in (template["debit_account"], template["credit_account"]) if not is_settlement_account(a)]
  vat_account = template.get("vat_account")
  if vat_account and vat_account not in _REVERSE_CHARGE_VAT_ACCOUNTS:
    accounts.append(vat_account)
  return _pattern_account_set([{"account": a} for a in accounts])


def is_routine_voucher_text(normalized_name: str) -> bool:
  """isRoutineVoucherText: bank or voucher text that names a bookkeeping routine, not a counterparty ("Lön", "Moms"):
  the SIE learner skips such voucher texts, and the bank-link learner such bank texts by the same list."""
  return normalized_name in SIE_SKIP_DESCRIPTIONS


def _js_months_back(d: date, months: int) -> date:
  """`new Date(d); cutoff.setMonth(cutoff.getMonth() - months)` on a calendar day: a day past the target month's end
  rolls forward into the next month, as setMonth does."""
  total = d.year * 12 + (d.month - 1) - months
  year, month0 = divmod(total, 12)
  return date(year, month0 + 1, 1) + timedelta(days=d.day - 1)


def _calendar_day(value: Any) -> date:
  """A SIE voucher's date as a calendar day (the parser's local-midnight Date)."""
  if hasattr(value, "date") and callable(value.date):
    return value.date()
  return value


async def populate_templates_from_sie_vouchers(
  session: AsyncSession,
  company_id: UUID | str,
  vouchers: Sequence[Mapping[str, Any]],
  recency_months: int | None = None,
) -> int:
  """Analyze SIE voucher history and create counterparty templates: vouchers grouped by normalized description and
  account set, filtered by dominance (>= 60%) and minimum occurrences (2). Simple patterns (one business account and
  at most one VAT entry) go on the legacy fields; others are stored as line_pattern. Returns the rows written."""
  if not vouchers:
    return 0

  months = 24 if recency_months is None else recency_months

  # Step 0: Recency filter
  max_date = _calendar_day(vouchers[0]["date"])
  for v in vouchers:
    if _calendar_day(v["date"]) > max_date:
      max_date = _calendar_day(v["date"])
  cutoff = _js_months_back(max_date, months)

  recent = [v for v in vouchers if _calendar_day(v["date"]) >= cutoff]
  if not recent:
    return 0

  # Step 1: Build counterparty groups
  groups: dict[str, _CounterpartyGroup] = {}
  for voucher in recent:
    raw_desc = voucher.get("description")
    desc = js_trim(raw_desc) if isinstance(raw_desc, str) else raw_desc
    if not desc:
      continue

    normalized = normalize_counterparty_name(desc)
    if not normalized or _utf16_len(normalized) < 2:
      continue
    if normalized in SIE_SKIP_DESCRIPTIONS:
      continue

    line_pattern = _extract_voucher_line_pattern(voucher["lines"])
    if line_pattern is None:
      continue

    # Group key: sorted set of non-settlement accounts, and the fiktiv-moms accounts, which the pattern leaves out:
    # import VAT and EU reverse charge on the same cost account are two shapes, and the dominant one decides (#997). So
    # are other moms on the same accounts (another rate, or moms of no one rate).
    account_set = _pattern_account_set(line_pattern.entries)
    group_key = f"{normalized}|{account_set}|{line_pattern.fiktiv_moms}|{line_pattern.vat_key}"

    group = groups.get(normalized)
    if group is None:
      group = _CounterpartyGroup(normalized, {}, {}, 0)
      groups[normalized] = group

    group.aliases[desc.lower()] = None
    group.total_count += 1

    voucher_date = _calendar_day(voucher["date"])
    pattern = group.patterns.get(group_key)
    if pattern is None:
      pattern = _MultiLinePatternCount(account_set, [], 0, voucher_date)
      group.patterns[group_key] = pattern
    pattern.voucher_patterns.append(line_pattern)
    pattern.count += 1
    if voucher_date > pattern.latest_date:
      pattern.latest_date = voucher_date

  # Step 2 & 3: Filter by dominance and compute confidence
  accepted: list[tuple[str, list[str], _MultiLinePatternCount, dict[str, Any], float]] = []
  for group in groups.values():
    if group.total_count < 2:
      continue

    dominant: _MultiLinePatternCount | None = None
    for p in group.patterns.values():
      if dominant is None or p.count > dominant.count:
        dominant = p
    if dominant is None:
      continue

    dominance = dominant.count / group.total_count
    if dominance < 0.6:
      continue

    # A dominant shape that teaches nothing leaves the counterparty untaught: a minority shape never stands in for it.
    fields = _template_fields_from_voucher_patterns(dominant.voucher_patterns)
    if fields is None:
      continue

    confidence = js_math_round(min(0.95, dominance * (1 - 1 / dominant.count)) * 100) / 100
    accepted.append((group.normalized_name, list(group.aliases), dominant, fields, confidence))

  if not accepted:
    return 0

  # Step 4: Batch write
  existing_templates = await _fetch_active_templates(session, company_id)
  # History without moms against a rated template is a correction only for a company known to book moms.
  vat_registered = await read_vat_registration(session, company_id)

  # Keyed by counterparty_name, then by alias: a renamed template keeps its old bank-derived key as an alias, and a
  # SIE re-import must update that row rather than insert a duplicate.
  template_map: dict[str, dict[str, Any]] = {}
  for t in existing_templates:
    template_map[t["counterparty_name"]] = t
  for t in existing_templates:
    for alias in t.get("counterparty_aliases") or []:
      if alias not in template_map:
        template_map[alias] = t

  count = 0
  for normalized_name, aliases, dominant, fields, confidence in accepted:
    existing = template_map.get(normalized_name)
    written = await insert_or_update_template(
      session,
      company_id,
      TemplateUpsertParams(
        counterparty_name=normalized_name,
        aliases=aliases,
        debit_account=fields["debit_account"],
        credit_account=fields["credit_account"],
        vat_treatment=fields["vat_treatment"],
        vat_account=fields["vat_account"],
        category=None,
        occurrence_count=dominant.count,
        confidence=confidence,
        last_seen_date=dominant.latest_date.isoformat(),
        source="sie_import",
        line_pattern=fields["line_pattern"],
        line_pattern_set=True,
        vat_registered=vat_registered,
      ),
      existing,
    )
    if written:
      count += 1

  return count
