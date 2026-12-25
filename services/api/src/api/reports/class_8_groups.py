"""Class 8 as the resultaträkning's uppställningsform splits it (port of src/lib/reports/class-8-groups.ts; ÅRL bilaga 2,
kostnadsslagsindelad, the form K2 and K3 both use): 80-84 finansiella poster, then Resultat efter finansiella poster, 88
bokslutsdispositioner, 89 skatter and 8990-8999 årets resultat. One definition for the resultaträkning and the resultatrapport.
85-87, which BAS leaves unused, get a block of their own above the line. Labels stay Swedish in both locales."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Literal

type Class8GroupKey = Literal["finansiella_poster", "ovriga_finansiella_poster", "bokslutsdispositioner", "skatter", "arets_resultat"]


@dataclass(frozen=True, slots=True)
class Class8Group:
  key: Class8GroupKey
  heading: str
  total_label: str
  # Whether the block counts in Resultat efter finansiella poster, the line that follows the last such block.
  above_result_after_financial: bool


_FINANSIELLA_POSTER = Class8Group("finansiella_poster", "Finansiella poster", "Summa finansiella poster", True)
_OVRIGA_FINANSIELLA_POSTER = Class8Group("ovriga_finansiella_poster", "Övriga finansiella poster", "Summa övriga finansiella poster", True)
_BOKSLUTSDISPOSITIONER = Class8Group("bokslutsdispositioner", "Bokslutsdispositioner", "Summa bokslutsdispositioner", False)
_SKATTER = Class8Group("skatter", "Skatter", "Summa skatter", False)
_ARETS_RESULTAT = Class8Group("arets_resultat", "Årets resultat", "Summa årets resultat", False)

# In the uppställningsform's order: every block above the line comes first.
CLASS_8_GROUPS = (_FINANSIELLA_POSTER, _OVRIGA_FINANSIELLA_POSTER, _BOKSLUTSDISPOSITIONER, _SKATTER, _ARETS_RESULTAT)

RESULT_AFTER_FINANCIAL_LABEL = "Resultat efter finansiella poster"


def class8_group_of(account: str) -> Class8Group:
  """class8GroupOf: the block of a class-8 account, by its kontogrupp, with årets resultat apart from the tax in 89."""
  kontogrupp = account[:2]
  if kontogrupp == "89" and account[2:3] == "9":
    return _ARETS_RESULTAT
  if "80" <= kontogrupp <= "84":
    return _FINANSIELLA_POSTER
  if kontogrupp == "88":
    return _BOKSLUTSDISPOSITIONER
  if kontogrupp == "89":
    return _SKATTER
  return _OVRIGA_FINANSIELLA_POSTER


def split_class8[T](items: Iterable[T], account_of: Callable[[T], str]) -> list[tuple[Class8Group, list[T]]]:
  """splitClass8: the items in their blocks, in order; a block without items is left out."""
  placed = [(class8_group_of(account_of(item)), item) for item in items]
  blocks = [(group, [item for of, item in placed if of is group]) for group in CLASS_8_GROUPS]
  return [(group, members) for group, members in blocks if members]
