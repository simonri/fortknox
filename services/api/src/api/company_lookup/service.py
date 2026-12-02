"""Company lookup services. Stubs for the parts other modules need before company_lookup is ported (PLAN 4.10)."""

from collections.abc import Callable, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

# src/lib/company-lookup/types.ts COMPANY_SUGGEST_MAX (stub value copied verbatim): rows the picker shows.
COMPANY_SUGGEST_MAX = 6


def to_company_suggestion(candidate: Any) -> dict[str, Any]:
  """src/lib/company-lookup/scb-suggestion.ts toCompanySuggestion: {orgNumber, name, city, legalEntityType, active},
  the SCB legal form code mapped to the TIC vocabulary (49 AB, 10 EF, 61 Ideell förening, ...) or None."""
  raise PortStub("src/lib/company-lookup/scb-suggestion.ts:toCompanySuggestion")


async def own_personal_number_hash(session: AsyncSession, user_id: UUID) -> str | None:
  """src/lib/company-lookup/own-firm.ts ownPersonalNumberHash: the hash of the personnummer the user's BankID identity
  verified (bankid_identities, only once its email is verified), or None."""
  raise PortStub("src/lib/company-lookup/own-firm.ts:ownPersonalNumberHash")


def offerable_search_hits[T](rows: Sequence[T], describe: Callable[[T], tuple[str | None, str | None]], own_hash: str | None) -> list[T]:
  """src/lib/company-lookup/own-firm.ts offerableSearchHits: the rows a name search may offer. A sole trader's firm
  (its org number is the owner's personnummer) only when it is the caller's own; `describe` gives each row's
  (orgNumber, legalForm)."""
  raise PortStub("src/lib/company-lookup/own-firm.ts:offerableSearchHits")


def addable_engagements(roles: Any, member_org_numbers: Sequence[str | None]) -> list[dict[str, Any]]:
  """src/lib/company-lookup/engagements.ts addableEngagements: the BankID engagements worth offering under "Lägg till
  företag": positions still held (positionEnd == null), in companies that still exist (not a ceased companyStatus),
  that are not among the member companies yet (compared through the shared org-number key). Anything that is not a
  list is no engagements."""
  raise PortStub("src/lib/company-lookup/engagements.ts:addableEngagements")
