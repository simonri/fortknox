"""The shapes of the enskild firma's declaration figures (src/lib/bokslut/enskild-firma/types.ts).

The tax mechanisms of an enskild firma are declaration-only: they never produce journal entries. The shapes are distinct
from the aktiebolag's proposed dispositions on purpose: every calculator here returns an EfDeclarationItem, which the wizard
and the NE-bilaga read and the bookkeeping engine never sees. The keys are the TS's, because the preview answers them."""

from decimal import Decimal
from typing import Any, Literal, NamedTuple, TypedDict

type EfDeclarationKind = Literal[
  "egenavgifter",
  "rantefordelning_positive",
  "rantefordelning_negative",
  "periodiseringsfond_avsattning",
  "periodiseringsfond_ateforing",
  "expansionsfond_avsattning",
  "expansionsfond_ateforing",
]


class EfDeclarationItem(TypedDict):
  kind: EfDeclarationKind
  # Short Swedish label for UI cards.
  label: str
  # One-sentence Swedish explanation.
  description: str
  # Always positive.
  amount: Decimal | int
  # The NE-bilaga ruta this lands in when the owner files ("R30", "R34", "R43").
  ne_ruta: str
  # Calculator-specific breakdown for the "Visa beräkning" panel.
  computation: dict[str, Any]
  # Never blockers.
  warnings: list[str]


class EfNeRutor(TypedDict):
  """NE-bilaga sida 2 (SKV 2161) as the preview fills it, whole kronor, one definition per ruta. The sums follow the form:
  R29 = R12 + R13..R28, R33 = R29 - R30 + R31 + R32, R35 = R33 - R34, R42 = R35 - R36 + R37 - R38 - R39 + R40 - R41. R12 is the
  booked result (R11); R13 and R14 are read from the BAS accounts the chart names as not deductible and not taxable; R15-R28
  and R38-R39 are not computed (0)."""

  R12: int
  R13: int
  R14: int
  R29: int
  R30: int
  R31: int
  R32: int
  R33: int
  R34: int
  R35: int
  R36: int
  R37: int
  R40: int
  R41: int
  R42: int
  R43: int


class EfNeBookedRow(NamedTuple):
  ruta: Literal["R12", "R13", "R14"]
  label: str
  sum: bool = False


EF_NE_BOOKED_ROWS: tuple[EfNeBookedRow, ...] = (
  EfNeBookedRow("R12", "Bokfört resultat", sum=True),
  EfNeBookedRow("R13", "Bokförda kostnader som inte ska dras av"),
  EfNeBookedRow("R14", "Bokförda intäkter som inte ska tas upp"),
)
"""R12-R14 as the form names them (Skatteverket's labels, Swedish in every locale): the booked result and the two adjustments
the books give. R12 is shown like a sum, always."""


class EfOvrigUppgift(TypedDict):
  """A field under "Övriga uppgifter" on NE-bilagan. Named by its SRU fältkod, which is the same in the 2025P4 and 2026P4
  packages, while the punkt number on the form shifts between years."""

  faltkod: Literal["8009", "8010", "8011", "8012"]
  label: str
  amount: int
