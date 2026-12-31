"""Company lookup services. Stubs for the parts other modules need before company_lookup is ported (PLAN 4.10)."""

from collections.abc import Callable, Sequence
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.invariants.org_number import org_number_key, registration_number_key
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


# src/lib/company-lookup/engagements.ts, ported ahead of company_lookup by tenancy.delta.01 (POST /select-company calls
# it on every request, so a raising stub would break "Lägg till företag"). TIC's companyStatus values for a company
# that has ceased to exist: a struck-off, merged or dissolved company keeps its last board in the register for good.
_CEASED_STATUS_PREFIXES = ("Deregistered", "Dissolved", "CompanyStruckOff")
_CEASED_STATUSES = frozenset({"BankruptcyProceedingsTerminated", "LiquidationTerminated"})


def is_ceased_company_status(status: str | None) -> bool:
  """src/lib/company-lookup/engagements.ts isCeasedCompanyStatus."""
  if not status:
    return False
  return status.startswith(_CEASED_STATUS_PREFIXES) or status in _CEASED_STATUSES


def addable_engagements(roles: Any, member_org_numbers: Sequence[str | None]) -> list[dict[str, Any]]:
  """src/lib/company-lookup/engagements.ts addableEngagements: the BankID engagements worth offering under "Lägg till
  företag": positions still held, in companies that still exist, that are not among the member companies yet. Both
  sides go through the shared org-number key (a sole trader's CompanyRoles entry is the 16-digit TIC registration
  number, the stored firm the 10-digit personnummer). `roles` is read straight from a jsonb column, so anything that is
  not a list is no engagements."""
  if not isinstance(roles, list):
    return []
  member_keys = {key for key in (org_number_key(n) for n in member_org_numbers) if key}

  def addable(role: Any) -> bool:
    # Loose == null on purpose: TIC has returned undefined for an open-ended position.
    if not isinstance(role, dict) or role.get("positionEnd") is not None:
      return False
    if is_ceased_company_status(role.get("companyStatus")):
      return False
    key = registration_number_key(role.get("companyRegistrationNumber"))
    return not key or key not in member_keys

  return [role for role in roles if addable(role)]


async def read_tic_purpose_spent(purpose: str) -> dict[str, Any] | None:
  """src/lib/tic-budget/status.ts readTicPurposeSpent: whether `purpose` has spent what this TIC quota cycle allows it,
  from Accounted's own counters (no Lens call), and the day the next cycle starts: {spent, resumesOn (YYYY-MM-DD)}.
  None when the counters cannot be read: the caller then claims nothing about the budget."""
  raise PortStub("src/lib/tic-budget/status.ts:readTicPurposeSpent")


async def bankid_signatory_proof(session: AsyncSession, user_ids: Sequence[str], org_number: str) -> Literal["proven", "not_signatory", "no_bankid"]:
  """src/lib/company-lookup/signatory.ts bankIdSignatoryProof: whether any of the people is a firmatecknare of the number by their own
  BankID (the register roles stored at their BankID login, counted only for a proven link and when read after it was linked). A failed
  read raises: not knowing is not a proof."""
  raise PortStub("src/lib/company-lookup/signatory.ts:bankIdSignatoryProof")
