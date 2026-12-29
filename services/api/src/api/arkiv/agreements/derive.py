"""What an agreement implies (src/lib/arkiv/agreements/derive.ts): HORIZON, ObligationDraft and DeadlineDraft, ported ahead by
corporate.api.05 for the manual agreements (stubs/corporate.csv). Deriving them from a document is arkiv.api.01's."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Final, Literal

HORIZON_PAST_DAYS: Final = 60
HORIZON_FUTURE_MONTHS: Final = 12

type ObligationKind = Literal["payment", "deposit", "first_payment", "residual", "amortisation", "interest"]


@dataclass(frozen=True, slots=True)
class ObligationDraft:
  kind: ObligationKind
  due_on: str
  amount: Decimal
  currency: str
  # Computed from other values rather than printed.
  estimate: bool
  fields: list[str]
  # Money leaving the company or arriving, as with a customer's fee.
  direction: Literal["out", "in"] = "out"


@dataclass(frozen=True, slots=True)
class DeadlineDraft:
  key: Literal["notice", "end", "maturity", "amortisation_start", "closing"]
  title: str
  due_on: str
  priority: Literal["important", "normal"]
  fields: list[str]
