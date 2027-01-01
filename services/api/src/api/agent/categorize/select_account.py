"""src/lib/agent/categorize/select-account.ts: the model's pick among the candidate accounts. A stub (PLAN 4.10) until
agent.api.04; the shapes are the TS's (RULINGS 1)."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from api.common.port_stub import PortStub


@dataclass(frozen=True, slots=True)
class AccountSelection:
  # The resolved BAS account; None when it needs a review.
  account: str | None
  category: str | None
  vat_treatment: str | None
  # Where the model read the purchase as taxed; 'domestic' when it said nothing or nothing fit.
  vat_case: str
  reverse_charge: bool
  # Which reverse-charge purchase the model read (eu_services or non_eu_services); None on any other treatment.
  reverse_charge_kind: str | None
  # Combined, uncalibrated confidence in [0, 1].
  confidence: float
  # The model's own stated confidence, kept separately (never trusted alone).
  model_confidence: Literal["high", "medium", "low"]
  # Self-consistency agreement fraction of the winning choice across samples.
  agreement: float
  reasoning: str
  choice: Mapping[str, Any]
  model: str
  # SHA-256 of the system prompt and the prompt the model was given.
  prompt_sha256: str | None
  # True when the resolved choice was one of the retrieved candidates.
  from_candidate: bool


async def select_account(
  *,
  company_id: str | None,
  transaction: Mapping[str, Any],
  underlag: str | None,
  candidates: Sequence[dict[str, Any]],
  entity_type: str,
  vat_registered: bool,
  samples: int | None = None,
) -> AccountSelection:
  """selectAccount: the model selects among the candidates, self-consistency sampled. `transaction` holds merchant_name,
  description, amount, date and currency."""
  raise PortStub("src/lib/agent/categorize/select-account.ts:selectAccount")
