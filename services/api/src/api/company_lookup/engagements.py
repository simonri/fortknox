"""BankID engagements: the companies a person holds a registered position in (port of src/lib/company-lookup/engagements.ts).

They come from TIC's CompanyRoles enrichment of Bolagsverket's register, fetched at every BankID login and stored per user in
bankid_enrichment. The register keeps a position for as long as the company keeps it, and a company that is struck off, merged away or
dissolved keeps its last board for good, so an open position (no positionEnd) is no sign of a live company. The company's own state is
companyStatus: absent without a registered status event, a TIC status code otherwise."""

from collections.abc import Mapping, Sequence
from typing import Any, Final

from api.common.invariants.org_number import org_number_key, registration_number_key

# Status families after which the company no longer exists, matched by prefix so that a sibling code is covered too (DeregisteredNewHolder,
# DissolvedByMergerProcedure, CompanyStruckOffOwnRequest).
_CEASED_STATUS_PREFIXES: Final = ("Deregistered", "Dissolved", "CompanyStruckOff")
# Proceedings that end with the company dissolved.
_CEASED_STATUSES: Final = frozenset({"BankruptcyProceedingsTerminated", "LiquidationTerminated"})


def is_ceased_company_status(status: str | None) -> bool:
  """Whether a CompanyRoles companyStatus says the company has ceased.

  Fails open: no status, an ongoing proceeding (LiquidationDecided), an event the company outlives (LiquidationEnds,
  BankruptcyTerminatedWithSurplus) and an unknown code all count as live. Hiding a real company is worse than listing a dead one: a pick
  still runs the journey's own register lookup, which stops on a ceased company."""
  if not status:
    return False
  return status.startswith(_CEASED_STATUS_PREFIXES) or status in _CEASED_STATUSES


def addable_engagements(roles: Any, member_org_numbers: Sequence[str | None]) -> list[dict[str, Any]]:
  """The engagements worth offering under "Lägg till företag": positions still held, in companies that still exist, that are not among the
  user's own companies yet.

  `member_org_numbers` are those of the user's non-archived companies as stored. Both sides go through the shared key, because a sole
  trader's CompanyRoles entry is the 16-digit TIC registration number while the firm is stored under the 10-digit personnummer. `roles` is
  read straight from a jsonb column, so anything that is not a list is no engagements."""
  if not isinstance(roles, list):
    return []
  member_keys = {key for number in member_org_numbers if (key := org_number_key(number))}

  def addable(role: Any) -> bool:
    if not isinstance(role, dict) or role.get("positionEnd") is not None:
      return False
    if is_ceased_company_status(role.get("companyStatus")):
      return False
    key = registration_number_key(role.get("companyRegistrationNumber"))
    return not key or key not in member_keys

  return [role for role in roles if addable(role)]


def may_have_bankid_engagements(app_metadata: Mapping[str, Any] | None) -> bool:
  """Whether an account can have engagements stored at all, so callers can skip the bankid_enrichment read. Only a BankID session writes
  them, and the same flow marks the account with bankid_pending and then bankid_linked. Unlinking sets the flag to false but keeps the
  key, so the key's presence decides, not its value."""
  return app_metadata is not None and ("bankid_linked" in app_metadata or "bankid_pending" in app_metadata)
