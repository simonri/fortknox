"""The key ratios a bostadsrättsförening gives in its förvaltningsberättelse: ÅRL 6 kap. 3 a § första stycket 1-5 and K3 38.3
a-b, for the year and the three previous years (38.5), computed as K3 38.6-38.11 define them (src/lib/bokslut/brf/key-ratios.ts).

  årsavgift per kvm upplåten med bostadsrätt     årsavgifter / kvm BR       (38.6)
  skuldsättning per kvm                          räntebärande skulder / kvm (38.7)
  skuldsättning per kvm upplåten med bostadsrätt räntebärande / kvm BR      (38.7, 38.3 a)
  sparande per kvm                               justerat resultat / kvm    (38.8)
  räntekänslighet (read as %)                    räntebärande / årsavgifter (38.9)
  energikostnad per kvm                          värme + el + vatten / kvm  (38.10)
  årsavgifternas andel av rörelseintäkterna, %   årsavgifter / rörelseint.  (38.11, 38.3 b)

"kvm" is every area the förening charges a fee or rent for, bostadsrätt and hyresrätt together; "kvm BR" only the area upplåten
med bostadsrätt (the comments to 38.6 and 38.7). Justerat resultat is årets resultat plus avskrivningar, utrangeringar and
kostnadsfört planerat underhåll, plus väsentliga kostnader and less väsentliga intäkter outside the normal activity (38.8).

The amounts are facts the förening states: what counts as årsavgift (38.6), which costs are värme, el and vatten, what was
planned underhåll. BAS has no accounts for them, so `ledger_facts_for_key_ratios` reads them through an account mapping the
förening sets once and the builder takes the amounts."""

import re
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict

from api.common.shared_types import TrialBalanceRow
from api.money import Number, round_ore, to_double

_ZERO = Decimal(0)


class EnergyCosts(TypedDict):
  varme: Number
  el: Number
  vatten: Number


class AbnormalActivity(TypedDict):
  intakter: Number
  kostnader: Number


class BrfKeyRatioYearInput(TypedDict):
  # The financial year's last day, the column's label.
  period_end: str
  # Årsavgifter as K3 38.6 defines them (consumption-based fees included, optional services not).
  arsavgifter: Number
  # Summa rörelseintäkter, lagerförändringar m.m. (38.11).
  rorelseintakter: Number
  # Räntebärande skulder på balansdagen (38.7, 38.9).
  rantebarande_skulder: Number
  # Kostnader för värme, el och vatten, re-invoiced costs included (38.10).
  energikostnader: EnergyCosts
  arets_resultat: Number
  avskrivningar: Number
  utrangeringar: Number
  # Kostnadsfört planerat underhåll (38.8 kommentar).
  planerat_underhall: Number
  # Väsentliga intäkter and kostnader outside the normal activity (38.8 andra stycket).
  ej_normal_verksamhet: AbnormalActivity
  # Kvadratmeter upplåtna med bostadsrätt (boarea and lokalarea).
  kvm_bostadsratt: Number
  # Kvadratmeter upplåtna med hyresrätt.
  kvm_hyresratt: Number


class BrfKeyRatios(TypedDict):
  period_end: str
  arsavgift_per_kvm_bostadsratt: Decimal | None
  skuldsattning_per_kvm: Decimal | None
  skuldsattning_per_kvm_bostadsratt: Decimal | None
  sparande_per_kvm: Decimal | None
  justerat_resultat: Decimal
  # Räntebärande skulder / årsavgifter, read as percent: how many percent the årsavgifter rise if the interest rate rises one
  # percentage point (38.9 kommentar: 100 000 000 / 7 750 000 = 12,90 procent).
  rantekanslighet: Decimal | None
  energikostnad_per_kvm: Decimal | None
  # Percent.
  arsavgifternas_andel_av_rorelseintakter: Decimal | None


type BrfKeyRatioIssueCode = Literal[
  "BRF_KEY_RATIOS_FEWER_THAN_FOUR_YEARS",
  "BRF_KEY_RATIOS_NO_AREA",
  "BRF_KEY_RATIOS_NO_ARSAVGIFTER",
  "BRF_KEY_RATIOS_NO_RORELSEINTAKTER",
]


class BrfKeyRatioIssue(TypedDict):
  code: BrfKeyRatioIssueCode
  period_end: str | None
  # The rule the issue is about.
  source: str


class BrfKeyRatioTable(TypedDict):
  # Newest year first, at most four (38.5).
  years: list[BrfKeyRatios]
  issues: list[BrfKeyRatioIssue]


def _ratio(numerator: Number, denominator: Number, *, scale: int = 1) -> Decimal | None:
  return round_ore(to_double(numerator) / to_double(denominator) * scale) if denominator > 0 else None


def _sum(amounts: Iterable[Number]) -> Decimal:
  return sum((Decimal(str(amount)) for amount in amounts), _ZERO)


def compute_brf_key_ratios(year: BrfKeyRatioYearInput) -> BrfKeyRatios:
  area = _sum([year["kvm_bostadsratt"], year["kvm_hyresratt"]])
  abnormal = year["ej_normal_verksamhet"]
  adjusted_result = round_ore(
    _sum(
      [
        year["arets_resultat"],
        year["avskrivningar"],
        year["utrangeringar"],
        year["planerat_underhall"],
        abnormal["kostnader"],
        -abnormal["intakter"],
      ]
    )
  )
  energy = year["energikostnader"]
  return {
    "period_end": year["period_end"],
    "arsavgift_per_kvm_bostadsratt": _ratio(year["arsavgifter"], year["kvm_bostadsratt"]),
    "skuldsattning_per_kvm": _ratio(year["rantebarande_skulder"], area),
    "skuldsattning_per_kvm_bostadsratt": _ratio(year["rantebarande_skulder"], year["kvm_bostadsratt"]),
    "sparande_per_kvm": _ratio(adjusted_result, area),
    "justerat_resultat": adjusted_result,
    "rantekanslighet": _ratio(year["rantebarande_skulder"], year["arsavgifter"]),
    "energikostnad_per_kvm": _ratio(_sum([energy["varme"], energy["el"], energy["vatten"]]), area),
    "arsavgifternas_andel_av_rorelseintakter": _ratio(year["arsavgifter"], year["rorelseintakter"], scale=100),
  }


def build_brf_key_ratio_table(years: Iterable[BrfKeyRatioYearInput]) -> BrfKeyRatioTable:
  """The four-year table (38.5), newest first. A förening younger than four years gives the years it has; the issue says so, so
  the reader can tell a short history from a missing input."""
  newest = sorted(years, key=lambda year: year["period_end"], reverse=True)[:4]
  issues: list[BrfKeyRatioIssue] = []
  if len(newest) < 4:
    issues.append({"code": "BRF_KEY_RATIOS_FEWER_THAN_FOUR_YEARS", "period_end": None, "source": "K3 38.5"})
  for year in newest:
    if year["kvm_bostadsratt"] <= 0:
      issues.append({"code": "BRF_KEY_RATIOS_NO_AREA", "period_end": year["period_end"], "source": "ÅRL 6 kap. 3 a §"})
    if year["arsavgifter"] <= 0:
      issues.append({"code": "BRF_KEY_RATIOS_NO_ARSAVGIFTER", "period_end": year["period_end"], "source": "K3 38.6"})
    if year["rorelseintakter"] <= 0:
      issues.append({"code": "BRF_KEY_RATIOS_NO_RORELSEINTAKTER", "period_end": year["period_end"], "source": "K3 38.11"})
  return {"years": [compute_brf_key_ratios(year) for year in newest], "issues": issues}


class EnergyAccounts(TypedDict):
  varme: Sequence[str]
  el: Sequence[str]
  vatten: Sequence[str]


class BrfKeyRatioAccountMapping(TypedDict):
  """Which accounts hold the amounts the key ratios need. Set once by the förening (its chart decides: BAS has no årsavgift or
  energy accounts). Prefixes, like "3010" or "461"."""

  arsavgifter: Sequence[str]
  energi: EnergyAccounts
  planerat_underhall: Sequence[str]
  utrangeringar: Sequence[str]
  # RANTEBARANDE_SKULDER_DEFAULT when left out.
  rantebarande_skulder: NotRequired[Sequence[str] | None]


# Interest-bearing debt in BAS: long-term borrowing (231x-237x), kontokredit (233x, 248x), short-term loans from credit
# institutions (241x) and other short-term loans (284x). Leverantörskrediter (2394) and depositions (2397) are not loans and are
# left out.
RANTEBARANDE_SKULDER_DEFAULT: tuple[str, ...] = ("231", "232", "233", "234", "235", "236", "237", "2391", "2393", "2395", "241", "248", "284")


def ledger_facts_for_key_ratios(rows: Iterable[TrialBalanceRow], mapping: BrfKeyRatioAccountMapping) -> dict[str, Any]:
  """The part of BrfKeyRatioYearInput the ledger holds: period movement (income positive) and closing balance (liability
  positive) by mapping."""
  rows = list(rows)

  def income(prefixes: Sequence[str]) -> Decimal:
    return round_ore(sum((row["period_credit"] - row["period_debit"] for row in rows if row["account_number"].startswith(tuple(prefixes))), _ZERO))

  def cost(prefixes: Sequence[str]) -> Decimal:
    return -income(prefixes) or _ZERO

  def closing_credit(prefixes: Sequence[str]) -> Decimal:
    return round_ore(sum((row["closing_credit"] - row["closing_debit"] for row in rows if row["account_number"].startswith(tuple(prefixes))), _ZERO))

  result = [row for row in rows if re.match("[3-8]", row["account_number"]) and not row["account_number"].startswith("899")]
  loans = mapping.get("rantebarande_skulder")
  energy: Mapping[str, Any] = mapping["energi"]
  return {
    "arsavgifter": income(mapping["arsavgifter"]),
    # Rörelseintäkter: BAS class 3 (nettoomsättning, övriga rörelseintäkter).
    "rorelseintakter": income(["3"]),
    "rantebarande_skulder": closing_credit(RANTEBARANDE_SKULDER_DEFAULT if loans is None else loans),
    "energikostnader": {kind: cost(energy[kind]) for kind in ("varme", "el", "vatten")},
    "arets_resultat": round_ore(sum((row["period_credit"] - row["period_debit"] for row in result), _ZERO)),
    # Avskrivningar on anläggningstillgångar (78xx).
    "avskrivningar": cost(["78"]),
    "utrangeringar": cost(mapping["utrangeringar"]),
    "planerat_underhall": cost(mapping["planerat_underhall"]),
  }
