"""Roles and vocabularies of the årsredovisning workflow (src/lib/bokslut/arsredovisning/workflow-schemas.ts).
The request schemas are in schemas.py, which imports more of the package than the modules that need these."""

import re
from typing import Literal, get_args

# What the revisor's påteckning says about the revisionsberättelse, as the profile stores it
# (annual_report_profiles.auditor_opinion). 'unmodified' and 'modified' follow the taxonomy's split between a
# revisionsberättelse without and with modifierade uttalanden; the others add the påteckningsmening the revisor writes
# when the revisionsberättelse avstyrker, or neither tillstyrker nor avstyrker, that the statements are adopted (the
# vallista RevisorspateckningRevisionsberattelseAvstyrktResultatrakningenBalansrakningenList). The mapping to taxonomy
# members lives in ixbrl/revisorspateckning.py.
type AuditorOpinion = Literal[
  "unmodified",
  "modified",
  "avstyrkt_rr_br",
  "avstyrkt_rr",
  "avstyrkt_br",
  "avstyrkt_rr_varken_br",
  "avstyrkt_br_varken_rr",
  "varken_rr_br",
  "varken_rr",
  "varken_br",
]

# The underskrifter roles ÅRL 2 kap. 7 § allows: the board and the VD.
type BoardSignerRole = Literal["Styrelseledamot", "Styrelseordförande", "VD", "Verkställande direktör"]
BOARD_SIGNER_ROLES: tuple[BoardSignerRole, ...] = get_args(BoardSignerRole.__value__)

# The revisor's roles in the roster. The revisor does not sign the årsredovisning: ABL 9 kap. 28 § andra stycket has the
# revisor make a hänvisning to the revisionsberättelse on it (the revisorspåteckning), and 28 a § has every revisor do so
# when there are several. The role is the title printed under the name and tagged as UnderskriftHandlingTitel;
# "Huvudansvarig revisor" is the revisor a registered revisionsbolag designates (ABL 9 kap. 19 §).
type AuditorSignerRole = Literal["Auktoriserad revisor", "Godkänd revisor", "Huvudansvarig revisor"]
AUDITOR_SIGNER_ROLES: tuple[AuditorSignerRole, ...] = get_args(AuditorSignerRole.__value__)

# Every roster role: the UI dropdown's set.
type SignerRole = Literal[
  "Styrelseledamot",
  "Styrelseordförande",
  "VD",
  "Verkställande direktör",
  "Auktoriserad revisor",
  "Godkänd revisor",
  "Huvudansvarig revisor",
]
SIGNER_ROLES: tuple[SignerRole, ...] = (*BOARD_SIGNER_ROLES, *AUDITOR_SIGNER_ROLES)

_AUDITOR_ROLE_KEYS = frozenset(role.lower() for role in AUDITOR_SIGNER_ROLES)


def is_auditor_role(role: str | None) -> bool:
  """Whether a roster role is one of the revisor's (case and spacing insensitive)."""
  return bool(role) and re.sub(r"\s+", " ", (role or "").strip()).lower() in _AUDITOR_ROLE_KEYS
