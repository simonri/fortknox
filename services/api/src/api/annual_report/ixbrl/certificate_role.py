"""The fastställelseintyg's företrädarroll (src/lib/bokslut/ixbrl/certificate-role.ts): an enumeration in Bolagsverket's comp-base
schema (se-comp-base 2020-12-01). Any other value is a schema error at Bolagsverket.

The signer roster speaks the app's vocabulary: a Styrelseordförande signs the intyg in the capacity of board member, and "VD"
abbreviates verkställande direktör. Who may sign is unchanged; only the word written into the document and sent to Bolagsverket is
translated here, where the role is written and not where it is stored."""

import re

_TAXONOMY_ROLES = {
  "styrelseledamot": "Styrelseledamot",
  "styrelseordförande": "Styrelseledamot",
  "styrelsesuppleant": "Styrelsesuppleant",
  "vd": "Verkställande direktör",
  "verkställande direktör": "Verkställande direktör",
  "likvidator": "Likvidator",
  "likvidatorssuppleant": "Likvidatorssuppleant",
}


def certificate_role(role: str) -> str:
  """An unknown role passes through unchanged, so the FactWriter's enumeration check fails generation loudly instead of a guess being
  filed."""
  return _TAXONOMY_ROLES.get(re.sub(r"\s+", " ", role.strip()).lower(), role)
