# ruff: noqa: E501 (the rule regexes are kept whole, as in the TS)
"""Pre-classifier for counterparty keys: routes a key before entity resolution (port of src/lib/parties/classify.ts).

Deterministic rules only; scored against the founder-labelled golden set on 2026-09-02 at 0.965 agreement (party
recall 0.99, non-party recall 0.93) on 180 held-out keys, see scripts/parties/README.md.

Label vocabulary (settled with the founder 2026-09-02):
- party: a real counterpart. AP prefixes always mean party. A marketplace or processor the company actually pays is a
  party; a card-platform line with an employee's name is a party; insurance premiums are parties.
- category: an expense description with no counterpart in it.
- payroll: salary, benefits, expense claims to a person.
- adjustment: periodisering, omföring, lagerförändring, nedskrivning, rättelse.
- authority: a state fee or tax where the counterpart is fixed.
- bank: bank fees and bank products.
- intermediary: a rail carrying someone else's money (Klarna, Swish, Zettle payouts).
- unsure: nothing to decide on.
"""

import math
from functools import cache
from typing import Literal, get_args

from api.accounts.bas_data import BAS_REFERENCE
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.parties.directory import match_seed_text

type PartyLabel = Literal["party", "category", "payroll", "adjustment", "authority", "bank", "intermediary", "unsure"]
PARTY_LABELS: tuple[PartyLabel, ...] = get_args(PartyLabel.__value__)

_STOP = frozenset(
  # fmt: off
  [
    "av",
    "och",
    "för",
    "via",
    "kort",
    "ej",
    "moms",
    "inkl",
    "exkl",
    "per",
    "utanför",
    "inom",
    "eu",
    "se",
    "ab",
    "till",
    "mot",
    "med",
    "från",
    "på",
    "i",
    "en",
    "ett",
    "den",
    "det",
    "som",
    "om",
    "utan",
    "the",
    "usd",
    "eur",
    "sek",
  ]
  # fmt: on
)

# Generic words voucher text uses for a category without a counterpart. Geographic tokens are deliberately absent:
# "taxi stockholm" reads as a party to the founder, "taxiresor och parkering" does not.
# fmt: off
GENERIC_WORDS: tuple[str, ...] = (
  "inköp", "inkp", "kvitto", "kvitton", "fika", "diesel", "bensin", "bränsle", "försäkring", "telefon", "mobil", "hyra",
  "lokalhyra", "frakt", "hosting", "julklapp", "frimärken", "utlägg", "hotell", "resa", "resor", "resekostnader",
  "registreringsavgift", "registeringsavgift", "tillsynsavgift", "årsavgift", "medlemsavgift", "serviceavgift", "anmälningsavgift", "expeditionsavgift",
  "biljett", "biljetter", "biljettkostnad", "taxi", "taxiresor", "parkering", "parkeringsavgifter", "representation",
  "måltidsrepresentation", "kollektivtrafik", "kollektivtra", "kontorsmaterial", "förbrukning", "förbrukningsmateriel",
  "frbrukningsmateriel", "programvara", "mjukvara", "licens", "avgift", "avgifter", "traktamente", "traktamenten",
  "bilersättning", "material", "varor", "tjänster", "tjnster", "faktura", "kostnad", "kostnader", "betalning", "utgift",
  "företagskvitto", "fretagskvitto", "fretagskvitton", "övriga", "personbilskostnader", "glykol", "lastbil", "verktyg",
  "abonnemang", "subscription", "ittjänster", "itprodukter", "inrikes", "utrikes", "utlandsk", "utländsk", "europeisk",
  "annonsering", "konsultarvoden", "momspliktig", "momsfri", "skattefritt", "utomlands", "internet", "överföring",
  "kortköputtag", "kortkp", "uttag", "avdragsgill", "avdragbar", "schablon", "person", "deltagare", "syfte", "möte",
  "samarbete", "rapporterad", "kundfaktura", "påminnelseavgifter", "avräkningsnota", "avrkningsnota", "fakturaservice",
  "påminnelse", "ränta", "dröjsmålsränta", "porto", "kontor", "lokal", "el", "vatten", "värme", "städning", "reparation",
  "underhåll", "service", "utbildning", "kurs", "litteratur", "tidningar", "bok", "böcker", "gåva", "gåvor", "mat",
  "lunch", "middag", "kaffe", "personal", "friskvård", "sjukvård", "arbetskläder", "skyddskläder",
)
# fmt: on

_NAME_SPLIT = js_re(r"[^a-zåäöé]+")


@cache
def _vocab() -> frozenset[str]:
  """GENERIC_WORDS plus the words of BAS account NAMES of class 4 and up. Descriptions name example vendors (Google,
  Facebook) and would make real parties look generic, the trap the July design found."""
  v = set(GENERIC_WORDS)
  for a in BAS_REFERENCE:
    if a["account_class"] < 4:
      continue
    for t in _NAME_SPLIT.split(a["account_name"].lower()):
      if len(t) >= 3:
        v.add(t)
  return frozenset(v)


_AP_PREFIX = js_re(r"^(levfakt|levfkt|lev\.?fakt\.?|leverantörsfaktura|leverantorsfaktura|levbet\.?|lev\.?bet\.?)\b")
_PAYROLL = js_re(r"\b(lön|löner|löne\w*|lneutbetalning|lönebesked|salary|semesterskuld|arbetsgivaravgift\w*)\b")
_ADJUSTMENT = js_re(
  r"(periodisering|omföring|omforing|lagerförändring|lagerforandring|nedskrivning|rättelse|rattelse|kostnadsföring|avskrivning|bokslut|kursdiff|valutakurs|eur till sek|omvänd betalningsskyldighet)"
)
_BANK = js_re(r"(bankkostnad|bankavgift|banktjänst|baspaket bank|bank årsavg|årsavg|avi överdrag|företagspaket)")
_AUTHORITY = js_re(
  r"\b(skatteverket|bolagsverket|transportstyrelsen|försäkringskassan|kronofogden|tullverket|skattekonto|finansinspektionen|arbetsförmedlingen|pensionsmyndigheten|migrationsverket|lantmäteriet|csn|polisen|domstol|tingsrätt|förvaltningsrätt)\b"
)
_INTERMEDIARY = js_re(r"\b(klarna|paypal|zettle|izettle|swish|payex|bankgirot|adyen|nets)\b")
_WHITESPACE = js_re(r"\s+")
_ALL_DIGITS = js_re(r"^\d+$")
_K_NUMBER = js_re(r"^k\d+$")


def _acct_num(a: str | None) -> float:
  """Number(a), 0 when not finite (Number(null) and Number('') are 0)."""
  if a is None:
    return 0
  s = js_trim(a)
  if s == "":
    return 0
  try:
    n = float(s)
  except ValueError:
    return 0
  return n if math.isfinite(n) else 0


def classify_key(key: str, acct: str | None = None) -> PartyLabel:
  """Classify a normalised counterparty key. `acct` is the dominant result account of the key's vouchers, used only
  to catch payroll booked on 70xx-72xx without a telling word in the text."""
  k = js_trim(key.lower())
  if not k:
    return "unsure"
  acct_n = _acct_num(acct)
  if _AP_PREFIX.search(k):
    return "party"
  if _PAYROLL.search(k) or 7010 <= acct_n <= 7299:
    return "payroll"
  if _ADJUSTMENT.search(k):
    return "adjustment"
  if _BANK.search(k):
    return "bank"
  if _AUTHORITY.search(k):
    return "authority"
  if _INTERMEDIARY.search(k):
    return "intermediary"
  # A brand the directory knows is a party however generic the rest of the text is: "sj biljetter" is SJ, not a
  # category, even though "sj" is too short to count as content below and "biljetter" is vocabulary.
  if match_seed_text(k):
    return "party"
  content = [t for t in _WHITESPACE.split(k) if len(t) >= 3 and not _ALL_DIGITS.search(t) and not _K_NUMBER.search(t) and t not in _STOP]
  if not content:
    return "unsure"
  v = _vocab()
  return "category" if all(t in v for t in content) else "party"
