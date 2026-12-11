"""The decision log's plug-in point for the bank side's offers (src/lib/suggestion-log/bank-line-suggestions.ts).

Typed stub (RULINGS 1), copied by platform.api.09 because api.common.composition.bank_line_suggestions implements it
before agent.api.25 ports the contract file; that chunk fills this module and closes the stubs row.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class BankLineSuggestions:
  module: str
  """The lib/modules id of the block that answers (Accounted's module ids, verbatim)."""
  rules_revision: Callable[[str], str]
  """rules_revision(company_id): the proposal rules the company's rows were offered under."""
  policy_version: Callable[[], str]
  propose: Callable[..., Awaitable[Any]]
  """propose(session, company_id, transactions) -> the offers."""
  confidence_band: Callable[[Any, Any], str]
  """confidence_band(proposal, direct_booking): how the direct-booking policy bands an offer."""
