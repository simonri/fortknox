"""The förvaltningsberättelse and note facts a bostadsrättsförening states under K3 kapitel 38 (BFNAR 2025:3) and ÅRL 6 kap.
3 a §, as typed inputs with one validator (src/lib/bokslut/brf/chapter-38-disclosures.ts). Nothing here is read from the
ledger: each is a fact the styrelse confirms. The key ratios themselves are key_ratios.py.

`BRF_DISCLOSURE_REQUIREMENTS` lists each requirement with its source and producer in the shape the K3 disclosure matrix takes,
applicable when the form's profile has filings.housing_key_ratios."""

from collections.abc import Iterator, Sequence
from decimal import Decimal
from typing import Literal, NamedTuple, TypedDict

from api.annual_report.brf.key_ratios import BrfKeyRatioTable
from api.common.zod import js_trim
from api.money import Number, round_ore

type EnergyKind = Literal["varme", "el", "vatten"]
_ENERGY: tuple[EnergyKind, ...] = ("varme", "el", "vatten")


class SiteLeasehold(TypedDict):
  tidigast_uppsagning: str | None
  avgaldsperiod_slut: str | None


class JointProperty(TypedDict):
  har_del: bool
  forvaltar: str | None


class MaintenancePlan(TypedDict):
  aktuell: bool
  teknisk_enligt_brl: bool


class ExcludedEnergy(TypedDict):
  varme: bool
  el: bool
  vatten: bool


class RevenueKind(TypedDict):
  slag: str
  belopp: Number


class BrfChapter38Input(TypedDict):
  # 38.2 a: privatbostadsföretag enligt IL 2 kap. 17 § (äkta förening) or not.
  privatbostadsforetag: bool | None
  # 38.2 b: the land is held med äganderätt or med tomträtt.
  markinnehav: Literal["aganderatt", "tomtratt"] | None
  # 38.2 andra stycket, when tomträtt: earliest uppsägning and when the avgäldsperiod ends.
  tomtratt: SiteLeasehold | None
  # 38.2 c and tredje stycket: part in a samfällighet, and what it manages.
  samfallighet: JointProperty | None
  # 38.2 d: an aktuell underhållsplan, and whether it is the BRL teknisk underhållsplan.
  underhallsplan: MaintenancePlan | None
  # 38.4: a key ratio that is not representative for the individual bostadsrätter, and why.
  nyckeltal_ej_representativa: str | None
  # 38.10 andra stycket: costs for värme, el or vatten not included in the årsavgift.
  energi_ej_i_arsavgift: ExcludedEnergy
  # ÅRL 6 kap. 3 a § andra stycket, 38.12: how future commitments are financed after a loss.
  forlust_finansiering: str | None
  # 38.17: the kinds of income in nettoomsättning with their amounts.
  nettoomsattning: Sequence[RevenueKind]
  # 38.17 andra meningen: what the årsavgift includes (värme, el, vatten, tv, bredband, parkering ...).
  arsavgift_innehall: str | None


type BrfDisclosureRequirementId = Literal[
  "brf.privatbostadsforetag",
  "brf.markinnehav",
  "brf.tomtratt",
  "brf.samfallighet",
  "brf.underhallsplan",
  "brf.nyckeltal",
  "brf.nyckeltal_representativa",
  "brf.energi_ej_i_arsavgift",
  "brf.forlust_finansiering",
  "brf.nettoomsattning",
  "brf.arsavgift_innehall",
  "brf.fond_yttre_underhall",
  "brf.kassaflodesanalys",
]


class BrfDisclosureRequirement(NamedTuple):
  id: BrfDisclosureRequirementId
  # Primary source.
  source: str
  # Where it is printed.
  placement: Literal["forvaltningsberattelse", "not", "balansrakning", "kassaflodesanalys"]
  # typed: the förening states it; generated: computed from the ledger and stated facts.
  producer: Literal["typed", "generated"]


BRF_DISCLOSURE_REQUIREMENTS: tuple[BrfDisclosureRequirement, ...] = (
  BrfDisclosureRequirement("brf.privatbostadsforetag", "K3 38.2 a", "forvaltningsberattelse", "typed"),
  BrfDisclosureRequirement("brf.markinnehav", "K3 38.2 b", "forvaltningsberattelse", "typed"),
  BrfDisclosureRequirement("brf.tomtratt", "K3 38.2 andra stycket", "forvaltningsberattelse", "typed"),
  BrfDisclosureRequirement("brf.samfallighet", "K3 38.2 c, tredje stycket", "forvaltningsberattelse", "typed"),
  BrfDisclosureRequirement("brf.underhallsplan", "K3 38.2 d", "forvaltningsberattelse", "typed"),
  BrfDisclosureRequirement("brf.nyckeltal", "ÅRL 6 kap. 3 a § första stycket; K3 38.3, 38.5-38.11", "forvaltningsberattelse", "generated"),
  BrfDisclosureRequirement("brf.nyckeltal_representativa", "K3 38.4", "forvaltningsberattelse", "typed"),
  BrfDisclosureRequirement("brf.energi_ej_i_arsavgift", "K3 38.10 andra stycket", "forvaltningsberattelse", "typed"),
  BrfDisclosureRequirement("brf.forlust_finansiering", "ÅRL 6 kap. 3 a § andra stycket; K3 38.12", "forvaltningsberattelse", "typed"),
  BrfDisclosureRequirement("brf.nettoomsattning", "K3 38.17 första stycket", "not", "typed"),
  BrfDisclosureRequirement("brf.arsavgift_innehall", "K3 38.17 andra stycket", "not", "typed"),
  BrfDisclosureRequirement("brf.fond_yttre_underhall", "K3 38.14-38.15; 6.3", "balansrakning", "generated"),
  BrfDisclosureRequirement("brf.kassaflodesanalys", "ÅRL 2 kap. 1 § andra stycket; K3 38.16", "kassaflodesanalys", "generated"),
)

type BrfDisclosureIssueCode = Literal[
  "BRF_PRIVATBOSTADSFORETAG_MISSING",
  "BRF_MARKINNEHAV_MISSING",
  "BRF_TOMTRATT_DATES_MISSING",
  "BRF_SAMFALLIGHET_MISSING",
  "BRF_SAMFALLIGHET_FORVALTAR_MISSING",
  "BRF_UNDERHALLSPLAN_MISSING",
  "BRF_FORLUST_FINANSIERING_MISSING",
  "BRF_NETTOOMSATTNING_MISSING",
  "BRF_NETTOOMSATTNING_DOES_NOT_TIE",
  "BRF_ARSAVGIFT_INNEHALL_MISSING",
]


class BrfDisclosureIssue(TypedDict):
  code: BrfDisclosureIssueCode
  requirement: BrfDisclosureRequirementId
  # Blocking issues stop a lock of the årsredovisning; a warning is shown.
  severity: Literal["blocking", "warning"]


class BrfChapter38Context(TypedDict):
  # Årets resultat: a loss requires the financing statement (6 kap. 3 a § andra stycket).
  arets_resultat: Number
  # Nettoomsättning in the resultaträkning, which the 38.17 specification must add up to.
  nettoomsattning: Number


def _filled(text: str | None) -> bool:
  return isinstance(text, str) and bool(js_trim(text))


def validate_brf_chapter_38(input_: BrfChapter38Input, context: BrfChapter38Context) -> list[BrfDisclosureIssue]:
  """What is missing or inconsistent in the stated chapter 38 facts."""
  return [{"code": code, "requirement": requirement, "severity": "blocking"} for code, requirement in _missing(input_, context)]


def _missing(input_: BrfChapter38Input, context: BrfChapter38Context) -> Iterator[tuple[BrfDisclosureIssueCode, BrfDisclosureRequirementId]]:
  if input_["privatbostadsforetag"] is None:
    yield "BRF_PRIVATBOSTADSFORETAG_MISSING", "brf.privatbostadsforetag"
  if input_["markinnehav"] is None:
    yield "BRF_MARKINNEHAV_MISSING", "brf.markinnehav"
  leasehold = input_["tomtratt"]
  if input_["markinnehav"] == "tomtratt" and not (leasehold and _filled(leasehold["tidigast_uppsagning"]) and _filled(leasehold["avgaldsperiod_slut"])):
    yield "BRF_TOMTRATT_DATES_MISSING", "brf.tomtratt"
  joint = input_["samfallighet"]
  if joint is None:
    yield "BRF_SAMFALLIGHET_MISSING", "brf.samfallighet"
  elif joint["har_del"] and not _filled(joint["forvaltar"]):
    yield "BRF_SAMFALLIGHET_FORVALTAR_MISSING", "brf.samfallighet"
  if input_["underhallsplan"] is None:
    yield "BRF_UNDERHALLSPLAN_MISSING", "brf.underhallsplan"
  if context["arets_resultat"] < 0 and not _filled(input_["forlust_finansiering"]):
    yield "BRF_FORLUST_FINANSIERING_MISSING", "brf.forlust_finansiering"
  if not input_["nettoomsattning"]:
    yield "BRF_NETTOOMSATTNING_MISSING", "brf.nettoomsattning"
  elif round_ore(sum((Decimal(str(row["belopp"])) for row in input_["nettoomsattning"]), Decimal(0))) != round_ore(context["nettoomsattning"]):
    yield "BRF_NETTOOMSATTNING_DOES_NOT_TIE", "brf.nettoomsattning"
  if not _filled(input_["arsavgift_innehall"]):
    yield "BRF_ARSAVGIFT_INNEHALL_MISSING", "brf.arsavgift_innehall"


def energy_exclusion_statements(input_: BrfChapter38Input) -> list[EnergyKind]:
  """The statements 38.10 andra stycket requires, one per cost the årsavgift does not include, in the order värme, el, vatten."""
  return [cost for cost in _ENERGY if input_["energi_ej_i_arsavgift"][cost]]


class BrfForvaltningsberattelseFacts(NamedTuple):
  """Everything the förvaltningsberättelse needs from chapter 38, validated."""

  input: BrfChapter38Input
  key_ratios: BrfKeyRatioTable
  energy_exclusions: list[EnergyKind]
  issues: list[BrfDisclosureIssue]


def build_brf_forvaltningsberattelse_facts(
  input_: BrfChapter38Input, key_ratios: BrfKeyRatioTable, context: BrfChapter38Context
) -> BrfForvaltningsberattelseFacts:
  return BrfForvaltningsberattelseFacts(input_, key_ratios, energy_exclusion_statements(input_), validate_brf_chapter_38(input_, context))
