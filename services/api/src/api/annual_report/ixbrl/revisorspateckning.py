"""The revisorspåteckning: the revisor's hänvisning to the revisionsberättelse on the årsredovisning (ABL 9 kap. 28 §
andra stycket; every revisor when there are several, 28 a §) (src/lib/bokslut/ixbrl/revisorspateckning.ts).

One builder for every renderer. Its inputs:
- the revisor slots of the signer roster (roles AUDITOR_SIGNER_ROLES): name, title, and the påteckning date (the
  slot's signed_at), and
- the profile's period facts: whether a revisionsberättelse is required, the registered revisionsbolag (when a firm is
  the revisor), and what the revisionsberättelse says (auditor_opinion).

Its output is IxbrlRevisorspateckning, which the iXBRL document tags in the signature section with the concepts the
taxonomy's "Undertecknande av företrädare och revisionspåteckning" delrapport defines (fsign):
- RevisorspateckningRevisionsberattelseEnligtStandardutformning (date) for a revisionsberättelse without modifierade
  uttalanden,
- RevisorspateckningRevisionsberattelseAvvikerStandardutformning (date) for one with them, plus the påteckningsmening
  vallista RevisorspateckningRevisionsberattelseAvstyrktResultatrakningenBalansrakningenList when the
  revisionsberättelse avstyrker, or neither tillstyrker nor avstyrker, that the statements are adopted,
- ValtRevisionsbolagsnamn for the firm, and per revisor the tuple UnderskriftRevisorspateckningTuple (tilltalsnamn,
  efternamn, titel, huvudansvarig revisor).
The PDF prints the same sentence from the same builder.
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NamedTuple

from api.annual_report.signature_pages import signature_date
from api.annual_report.workflow_schemas import AuditorOpinion, is_auditor_role


@dataclass(frozen=True)
class IxbrlRevisor:
  first_name: str
  last_name: str
  # The roster role, tagged as UnderskriftHandlingTitel.
  titel: str
  # True for the revisionsbolag's huvudansvarig revisor; None without a firm.
  huvudansvarig: bool | None
  # Påteckning date (YYYY-MM-DD); None while not recorded.
  signed_date: str | None


@dataclass(frozen=True)
class IxbrlRevisorspateckning:
  # A revisionsberättelse is required for the period (profile answer).
  required: bool
  # Registered revisionsbolag elected as revisor, or None.
  revisionsbolag: str | None
  # What the revisionsberättelse says; None while unanswered.
  opinion: AuditorOpinion | None
  revisorer: list[IxbrlRevisor]


class OpinionDefinition(NamedTuple):
  # True for a revisionsberättelse with modifierade uttalanden.
  modified: bool
  # se-mem-base member of the påteckningsmening vallista, or None.
  member: str | None = None
  # The påteckningsmening after "Jag har i denna" / "Vi har i denna".
  sentence: str | None = None


# auditor_opinion -> taxonomy. The member names (the misspelt "Balanstrakning" included) and sentences are the K2 AB
# 2024-09-12 element list's (sheet "Undertecknande av företrädare", rows 1245-1252); the K3 2021-10-31 fsign form holds
# the same members.
AUDITOR_OPINION_DEFINITIONS: dict[AuditorOpinion, OpinionDefinition] = {
  "unmodified": OpinionDefinition(False),
  "modified": OpinionDefinition(True),
  "avstyrkt_rr_br": OpinionDefinition(
    True,
    "RevisorspateckningMeningAvstyrktAttResultatrakningBalansrakningFaststallsMember",
    "avstyrkt att resultaträkningen och balansräkningen fastställs",
  ),
  "avstyrkt_rr": OpinionDefinition(True, "RevisorspateckningMeningAvstyrktAttResultatrakningFaststallsMember", "avstyrkt att resultaträkningen fastställs"),
  "avstyrkt_br": OpinionDefinition(True, "RevisorspateckningMeningAvstyrktAttBalansrakningFaststallsMember", "avstyrkt att balansräkningen fastställs"),
  "avstyrkt_rr_varken_br": OpinionDefinition(
    True,
    "RevisorspateckningMeningAvstyrktAttResultatrakningVarkenTillEllerAvstyrktBalansrakningFaststallsMember",
    "avstyrkt att resultaträkningen fastställs och varken till- eller avstyrkt att balansräkningen fastställs",
  ),
  "avstyrkt_br_varken_rr": OpinionDefinition(
    True,
    "RevisorspateckningMeningAvstyrktAttBalanstrakningVarkenTillEllerAvstyrktResultatrakningFaststallsMember",
    "avstyrkt att balansräkningen fastställs och varken till- eller avstyrkt att resultaträkningen fastställs",
  ),
  "varken_rr_br": OpinionDefinition(
    True,
    "RevisorspateckningMeningVarkenTillEllerAvstyrktAttResultatrakningBalansrakningFaststallsMember",
    "varken till- eller avstyrkt att resultaträkningen och balansräkningen fastställs",
  ),
  "varken_rr": OpinionDefinition(
    True,
    "RevisorspateckningMeningVarkenTillEllerAvstyrktAttResultatrakningFaststallsMember",
    "varken till- eller avstyrkt att resultaträkningen fastställs",
  ),
  "varken_br": OpinionDefinition(
    True,
    "RevisorspateckningMeningVarkenTillEllerAvstyrktAttBalansrakningFaststallsMember",
    "varken till- eller avstyrkt att balansräkningen fastställs",
  ),
}


def _plural(revisor_count: int, has_firm: bool) -> bool:
  """Whether the påteckning speaks in the plural: several revisors (ABL 9 kap. 28 a §), or a revisionsbolag, which the
  official K3 example (faststalld arsredovisning k3 exempel 3, 2021) writes as "Vår revisionsberättelse" with one
  signing revisor."""
  return revisor_count > 1 or has_firm


def pateckning_lead(revisor_count: int, has_firm: bool = False) -> str:
  """ "Min revisionsberättelse har lämnats", or "Vår" for several revisors or a firm."""
  return f"{'Vår' if _plural(revisor_count, has_firm) else 'Min'} revisionsberättelse har lämnats"


def pateckning_mening(opinion: AuditorOpinion | None, revisor_count: int, has_firm: bool = False) -> str | None:
  """The påteckningsmening ("Jag har i denna avstyrkt att ..."), or None."""
  sentence = AUDITOR_OPINION_DEFINITIONS[opinion].sentence if opinion else None
  return f"{'Vi' if _plural(revisor_count, has_firm) else 'Jag'} har i denna {sentence}." if sentence else None


def pateckning_datum(signed_dates: Sequence[str | None]) -> str | None:
  """The date of the påteckning, from every revisor's: the revisionsberättelse is one document even when several
  revisors sign it (28 a §), so the latest recorded date is the day it was given. None until every revisor's date is
  recorded."""
  recorded = [day for day in signed_dates if day]
  return max(recorded) if recorded and len(recorded) == len(signed_dates) else None


def _split_name(full_name: str) -> tuple[str, str]:
  parts = full_name.split() or [""]
  return (parts[0], parts[0]) if len(parts) == 1 else (" ".join(parts[:-1]), parts[-1])


@dataclass(frozen=True)
class PateckningFacts:
  """The påteckning's facts that are not a person's: the revisionsbolag and the opinion."""

  firm_name: str | None
  opinion: AuditorOpinion | None


def _trimmed(value: str | None) -> str | None:
  return (value or "").strip() or None


def version_pateckning_facts(rows: Iterable[Mapping[str, Any]], profile: Mapping[str, Any] | None) -> PateckningFacts | None:
  """The påteckning facts a locked version shows, so that it renders as it was signed (BFL 7 kap. 1 §):

  - no revisor slot bound to the version: no påteckning, None, whatever the profile says now (a version locked before
    the revisor package, or for a company without revisor, renders as it was locked);
  - every revisor slot signed: the opinion and revisionsbolag frozen on the slots as the påteckning was given;
  - a revisor slot still pending: the profile as it stands, since the påteckning is not given yet (`profile` None reads
    as not answered)."""
  revisorer = [row for row in rows if is_auditor_role(row["role"])]
  if not revisorer:
    return None
  if all(row["signed_at"] for row in revisorer):
    frozen = next((row for row in revisorer if row.get("pateckning_opinion")), revisorer[0])
    return PateckningFacts(_trimmed(frozen.get("pateckning_firm_name")), frozen.get("pateckning_opinion"))
  profile = profile or {}
  return PateckningFacts(_trimmed(profile.get("auditor_firm_name")), profile.get("auditor_opinion"))


def split_roster[Row: Mapping[str, Any]](rows: Iterable[Row]) -> tuple[list[Row], list[Row]]:
  """(board rows, revisor rows) of a roster, declined slots dropped."""
  active = [row for row in rows if row.get("status") != "declined"]
  return [row for row in active if not is_auditor_role(row["role"])], [row for row in active if is_auditor_role(row["role"])]


def build_revisorspateckning(revisor_rows: Sequence[Mapping[str, Any]], profile: Mapping[str, Any]) -> IxbrlRevisorspateckning | None:
  """The påteckning from the roster's revisor rows and the profile. None when no revisionsberättelse is required and no
  revisor is in the roster: the document then has no påteckning at all."""
  required = profile["auditor_report_required"] is True
  if not required and not revisor_rows:
    return None
  firm = _trimmed(profile["auditor_firm_name"])
  revisorer: list[IxbrlRevisor] = []
  for row in revisor_rows:
    first_name, last_name = _split_name(row["signer_name"])
    titel = row["role"].strip()
    huvudansvarig = re.fullmatch("huvudansvarig revisor", titel, re.IGNORECASE) is not None if firm else None
    revisorer.append(IxbrlRevisor(first_name, last_name, titel, huvudansvarig, signature_date(row["signed_at"])))
  return IxbrlRevisorspateckning(required, firm, profile["auditor_opinion"], revisorer)
