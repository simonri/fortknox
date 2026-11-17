# ruff: noqa: E501 (the form and country tables are kept whole, as in the TS)
"""Parties: which company a voucher text is talking about (port of src/lib/parties/name-extract.ts, ported early by
parties.api.01).

Descriptions written by people and by the assistant carry the counterpart somewhere inside a sentence: "1511768101 ·
Visma Spcs AB, faktura 2025-10-02", "Utlägg Framer · Framer B.V. (NL), webbdesignverktyg". This module names them. It
anchors on legal-form words (AB, Inc., B.V., GmbH, Oy, ...) and on country words, and reads EU VAT numbers out of the
text. Nothing is generated: every candidate is a substring of the text, returned in the order worth trying against a
register. A foreign legal form or country means SCB's register cannot hold the company.

The TS regexes carry the `u` flag. Under it JS keeps `\\b`, `\\d` and `\\w` ASCII, which api.common.js_regex
reproduces, so the patterns are compiled with js_re (its `i` flag is Python's Unicode case folding, as `iu` is in
JS). `\\p{L}` has no `re` counterpart and is tested with str.isalpha() (ledger_key.has_letter).
"""

from dataclasses import dataclass
from typing import Literal

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.parties.ledger_key import display_name_from_voucher_text, has_letter

type NameSource = Literal["legal_form", "country", "head"]


@dataclass(slots=True)
class NameCandidate:
  # The name as written, with its legal form when there is one.
  name: str
  # Not a Swedish legal person: SCB's register cannot hold it.
  foreign: bool
  source: NameSource
  # Canonical legal form, e.g. 'AB', 'B.V.', 'Inc.'.
  legal_form: str | None = None
  # ISO 3166-1 alpha-2 when the form or the text says so.
  country: str | None = None

  def to_dict(self) -> dict[str, object]:
    """The TS object: legalForm and country only when set."""
    out: dict[str, object] = {"name": self.name}
    if self.legal_form is not None:
      out["legalForm"] = self.legal_form
    if self.country is not None:
      out["country"] = self.country
    out["foreign"] = self.foreign
    out["source"] = self.source
    return out


@dataclass(frozen=True, slots=True)
class VatNumberHit:
  vat: str
  country: str


@dataclass(frozen=True, slots=True)
class _FormSpec:
  pattern: str
  canonical: str
  foreign: bool
  case_sensitive: bool
  country: str | None = None


# Order matters where one form contains another (Pte. Ltd. before Ltd, Oyj before Oy, ASA before AS, AB (publ) before AB).
_FORMS: tuple[_FormSpec, ...] = (
  _FormSpec(r"AB\s*\(publ\)", "AB (publ)", False, True),
  _FormSpec(r"Aktiebolag(?:et)?", "AB", False, False),
  _FormSpec(r"AB", "AB", False, True),
  _FormSpec(r"HB", "HB", False, True),
  _FormSpec(r"KB", "KB", False, True),
  _FormSpec(r"ekonomisk förening", "ek. för.", False, False),
  _FormSpec(r"ek\.?\s*för\.?", "ek. för.", False, False),
  _FormSpec(r"Pte\.?\s*Ltd\.?", "Pte. Ltd.", True, False, "SG"),
  _FormSpec(r"Pty\.?\s*Ltd\.?", "Pty Ltd", True, False, "AU"),
  _FormSpec(r"Inc\.?", "Inc.", True, True, "US"),
  _FormSpec(r"Incorporated", "Inc.", True, False, "US"),
  _FormSpec(r"Corp\.?", "Corp.", True, True, "US"),
  _FormSpec(r"Corporation", "Corp.", True, False, "US"),
  _FormSpec(r"LLC|L\.L\.C\.", "LLC", True, True, "US"),
  _FormSpec(r"PBC", "PBC", True, True, "US"),
  _FormSpec(r"Ltd\.?", "Ltd", True, True),
  _FormSpec(r"Limited", "Ltd", True, False),
  _FormSpec(r"PLC|plc", "PLC", True, True, "GB"),
  _FormSpec(r"LLP", "LLP", True, True),
  _FormSpec(r"GmbH(?:\s*&\s*Co\.?\s*KG)?", "GmbH", True, True, "DE"),
  _FormSpec(r"e\.V\.", "e.V.", True, True, "DE"),
  _FormSpec(r"AG", "AG", True, True),
  _FormSpec(r"B\.V\.|BV", "B.V.", True, True, "NL"),
  _FormSpec(r"N\.V\.|NV", "N.V.", True, True, "NL"),
  _FormSpec(r"Oyj", "Oyj", True, True, "FI"),
  _FormSpec(r"Oy", "Oy", True, True, "FI"),
  _FormSpec(r"ApS", "ApS", True, True, "DK"),
  _FormSpec(r"A/S", "A/S", True, True, "DK"),
  _FormSpec(r"ASA", "ASA", True, True, "NO"),
  _FormSpec(r"AS", "AS", True, True),
  _FormSpec(r"S\.A\.S\.|SAS", "SAS", True, True, "FR"),
  _FormSpec(r"SARL|S\.à\.?\s?r\.l\.|Sàrl|Sarl", "SARL", True, True),
  _FormSpec(r"S\.A\.", "S.A.", True, True),
  _FormSpec(r"S\.L\.", "S.L.", True, True, "ES"),
  _FormSpec(r"S\.r\.l\.|Srl", "S.r.l.", True, True, "IT"),
  _FormSpec(r"S\.p\.A\.|SpA", "S.p.A.", True, True, "IT"),
  _FormSpec(r"Kft\.?", "Kft.", True, True, "HU"),
  _FormSpec(r"Zrt\.?", "Zrt.", True, True, "HU"),
  _FormSpec(r"Sp\.?\s*z\s*o\.?\s*o\.?", "Sp. z o.o.", True, False, "PL"),
  _FormSpec(r"UAB", "UAB", True, True, "LT"),
  _FormSpec(r"OÜ", "OÜ", True, True, "EE"),
  _FormSpec(r"SIA", "SIA", True, True, "LV"),
  _FormSpec(r"s\.r\.o\.", "s.r.o.", True, False),
  _FormSpec(r"d\.o\.o\.", "d.o.o.", True, False),
  _FormSpec(r"Lda\.?", "Lda", True, True, "PT"),
)

_FORM_REGEXES = tuple((f, js_re(f"(?:^|[\\s(])({f.pattern})(?=$|[\\s.,;:)])", "" if f.case_sensitive else "i")) for f in _FORMS)

# Country words as they appear in voucher text, Swedish and English.
_COUNTRY_WORDS = tuple(
  (js_re(source, flags), country)
  for source, flags, country in (
    (r"\b(?:Sverige|Sweden)\b", "i", "SE"),
    (r"\b(?:Ireland|Irland)\b", "i", "IE"),
    (r"\b(?:USA|U\.S\.A\.|United States)\b", "i", "US"),
    (r"\b(?:UK|U\.K\.|United Kingdom|Storbritannien|England)\b", "", "GB"),
    (r"\b(?:Nederländerna|Netherlands|Holland)\b", "i", "NL"),
    (r"\b(?:Cypern|Cyprus)\b", "i", "CY"),
    (r"\b(?:Tyskland|Germany|Deutschland)\b", "i", "DE"),
    (r"\b(?:Finland)\b", "i", "FI"),
    (r"\b(?:Danmark|Denmark)\b", "i", "DK"),
    (r"\b(?:Norge|Norway)\b", "i", "NO"),
    (r"\b(?:Frankrike|France)\b", "i", "FR"),
    (r"\b(?:Spanien|Spain)\b", "i", "ES"),
    (r"\b(?:Italien|Italy)\b", "i", "IT"),
    (r"\b(?:Singapore)\b", "i", "SG"),
    (r"\b(?:Estland|Estonia)\b", "i", "EE"),
    (r"\b(?:Lettland|Latvia)\b", "i", "LV"),
    (r"\b(?:Litauen|Lithuania)\b", "i", "LT"),
    (r"\b(?:Polen|Poland)\b", "i", "PL"),
    (r"\b(?:Schweiz|Switzerland)\b", "i", "CH"),
    (r"\b(?:Österrike|Austria)\b", "i", "AT"),
    (r"\b(?:Belgien|Belgium)\b", "i", "BE"),
    (r"\b(?:Luxemburg|Luxembourg)\b", "i", "LU"),
    (r"\b(?:Portugal)\b", "i", "PT"),
    (r"\b(?:Tjeckien|Czechia|Czech Republic)\b", "i", "CZ"),
    (r"\b(?:Ungern|Hungary)\b", "i", "HU"),
    (r"\b(?:Kanada|Canada)\b", "i", "CA"),
    (r"\b(?:Australien|Australia)\b", "i", "AU"),
    (r"\b(?:Indien|India)\b", "i", "IN"),
    (r"\b(?:Kina|China)\b", "i", "CN"),
    (r"\b(?:Japan)\b", "i", "JP"),
  )
)

# Two- or three-letter codes only inside parentheses: "(NL)", "(USA)".
_CODE_IN_PARENS = js_re(r"\((?:[^()]*?,\s*)?([A-Z]{2,3})\)")
_CODE_MAP = {
  "USA": "US", "US": "US", "UK": "GB", "GB": "GB", "IE": "IE", "NL": "NL", "CY": "CY", "DE": "DE", "FI": "FI", "DK": "DK", "NO": "NO",
  "FR": "FR", "ES": "ES", "IT": "IT", "SG": "SG", "EE": "EE", "LV": "LV", "LT": "LT", "PL": "PL", "CH": "CH", "AT": "AT", "BE": "BE",
  "LU": "LU", "PT": "PT", "CZ": "CZ", "HU": "HU", "CA": "CA", "AU": "AU", "IN": "IN", "CN": "CN", "JP": "JP", "SE": "SE",
}  # fmt: skip

# Words that precede a name without being part of it.
_LEAD_WORDS = frozenset(
  {
    *("utlägg", "faktura", "fakturor", "leverantörsfaktura", "levfakt", "levfkt", "kundfaktura", "kvitto", "betalning"),
    *("kundbet", "kundbetalning", "kundinbetalning", "levbet", "leverantörsbetalning", "utbet", "inbet", "betalt", "betald"),
    *("delbetalning", "delbet", "inbetalning", "utbetalning", "till", "från", "av", "för", "hos", "via", "och", "rättelse"),
    *("ankomst", "ref", "inköp", "köp", "abonnemang", "prenumeration", "månadsavgift", "avgift", "konsult", "tjänst"),
    *("kortköp/uttag", "kortköp", "uttag", "överföring", "internet", "bg-bet.", "bg-bet", "pg-bet.", "autogiro"),
  }
)

_VAT_RE = js_re(r"\b(AT|BE|BG|HR|CY|CZ|DK|EE|FI|FR|DE|EL|HU|IE|IT|LV|LT|LU|MT|NL|PL|PT|RO|SK|SI|ES|SE|GB|XI)\s?([0-9A-Z]{8,12})\b", "g")
_VAT_SWEDEN = js_re(r"VAT\s?-?\s?Sweden", "gi")
_DIGIT = js_re(r"\d", "g")
_SEGMENT_SPLIT = js_re(r"\s*(?:·|,|;|:|\||\n|\s[-–—]\s)\s*")
_SPACES = js_re(r"\s+")
_TOKEN_EDGES = js_re(r"^[(\"'`]+|[)\"'`]+$", "g")
_TOKEN_EDGES_DOT = js_re(r"^[(\"'`]+|[)\"'`.]+$", "g")
_DATE_TOKEN = js_re(r"^\d{4}-\d{2}(-\d{2})?$")


def _strip_vat_sweden(text: str) -> str:
  # "VAT-Sweden 25%" is a tax line on foreign invoices, not a country.
  return _VAT_SWEDEN.sub(" ", text)


def has_country_word(name: str) -> bool:
  """Whether a name carries a country word ("Anthropic Ireland", "Visma Sverige"): a legal entity, not a brand."""
  cleaned = _strip_vat_sweden(name)
  return any(re_.search(cleaned) for re_, _ in _COUNTRY_WORDS)


def _country_hint(text: str) -> str | None:
  cleaned = _strip_vat_sweden(text)
  m = _CODE_IN_PARENS.search(cleaned)
  code = m.group(1) if m else None
  if code and code in _CODE_MAP:
    return _CODE_MAP[code]
  for re_, country in _COUNTRY_WORDS:
    if re_.search(cleaned):
      return country
  return None


def extract_vat_numbers(text: str) -> list[VatNumberHit]:
  """EU-style VAT numbers written in the text, deduplicated, SE included."""
  out: dict[str, VatNumberHit] = {}
  for m in _VAT_RE.finditer(text):
    body = m.group(2)
    if len(_DIGIT.findall(body)) < 7:
      continue
    vat = f"{m.group(1)}{body}"
    if vat not in out:
      out[vat] = VatNumberHit(vat=vat, country=m.group(1))
  return list(out.values())


def _split_segments(text: str) -> list[str]:
  return [s for s in (js_trim(s) for s in _SEGMENT_SPLIT.split(text)) if s]


def _name_tokens_before(before: str) -> list[str]:
  tokens = [t for t in _SPACES.split(js_trim(before)) if t]
  # A parenthesis closes whatever came before it: "(ankomst 2) Acme".
  last_paren = max((i for i, t in enumerate(tokens) if ")" in t), default=-1)
  if last_paren >= 0:
    tokens = tokens[last_paren + 1 :]
  while tokens:
    bare = _TOKEN_EDGES.sub("", tokens[0])
    if not has_letter(bare) or bare.lower() in _LEAD_WORDS or _DATE_TOKEN.search(bare):
      tokens.pop(0)
      continue
    break
  return [_TOKEN_EDGES_DOT.sub("", t) for t in tokens[-6:]]


def _legal_form_candidate(segment: str, nxt: str | None, whole: str) -> NameCandidate | None:
  best: tuple[int, int, _FormSpec] | None = None
  for spec, re_ in _FORM_REGEXES:
    m = re_.search(segment)
    if not m:
      continue
    index = m.start() + len(m.group(0)) - len(m.group(1))
    if best is None or index < best[0]:
      best = (index, len(m.group(1)), spec)
  if best is None:
    return None
  index, length, spec = best
  tokens = _name_tokens_before(segment[:index])
  if not tokens:
    return None
  after = f"{segment[index + length :]} {nxt if nxt is not None else ''}"
  country = spec.country or _country_hint(after) or _country_hint(whole)
  return NameCandidate(name=f"{' '.join(tokens)} {spec.canonical}", legal_form=spec.canonical, country=country, foreign=spec.foreign, source="legal_form")


def _country_candidate(segment: str) -> NameCandidate | None:
  for re_, country in _COUNTRY_WORDS:
    if country == "SE":
      continue
    m = re_.search(_strip_vat_sweden(segment))
    if not m:
      continue
    tokens = _name_tokens_before(segment[: m.start()])
    if not tokens or len(tokens) > 4:
      return None
    return NameCandidate(name=f"{' '.join(tokens)} {m.group(0)}", country=country, foreign=True, source="country")
  return None


def _utf16_len(s: str) -> int:
  return len(s.encode("utf-16-le", "surrogatepass")) // 2


def extract_name_candidates(text: str) -> list[NameCandidate]:
  """Name candidates in the order worth trying: Swedish legal persons first, then names anchored on a country word,
  then the cleaned head of the text. The head is marked foreign when the text as a whole points abroad."""
  out: list[NameCandidate] = []
  seen: set[str] = set()

  def push(c: NameCandidate | None) -> None:
    if c is None:
      return
    k = c.name.lower()
    if k in seen:
      return
    seen.add(k)
    out.append(c)

  segments = _split_segments(text)
  forms: list[NameCandidate] = []
  countries: list[NameCandidate] = []
  for i, seg in enumerate(segments):
    f = _legal_form_candidate(seg, segments[i + 1] if i + 1 < len(segments) else None, text)
    if f:
      forms.append(f)
    else:
      c = _country_candidate(seg)
      if c:
        countries.append(c)
  for c in forms:
    if not c.foreign:
      push(c)
  for c in forms:
    if c.foreign:
      push(c)
  for c in countries:
    push(c)

  head = display_name_from_voucher_text(text)
  if _utf16_len(head) >= 2:
    text_country = _country_hint(text)
    foreign_vat = any(v.country != "SE" for v in extract_vat_numbers(text))
    foreign = any(c.foreign for c in out) or (text_country is not None and text_country != "SE") or foreign_vat
    push(NameCandidate(name=head, country=text_country if text_country and text_country != "SE" else None, foreign=foreign, source="head"))
  return out


__all__ = ["NameCandidate", "VatNumberHit", "extract_name_candidates", "extract_vat_numbers", "has_country_word"]
