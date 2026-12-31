"""Whether a person is a firmatecknare of an organisationsnummer, proven with their own BankID (port of src/lib/company-lookup/signatory.ts).

An org number is typed into the company settings, not proven. Where a company's number opens something that belongs to the real company (its
mail in a digital mailbox), the person asking has to show they may act for it. The proof is the one a BankID login already brings: TIC's
CompanyRoles enrichment of Bolagsverket's register, stored per user in bankid_enrichment.

The roles count only for a proven link (email_verified_at, api.company_lookup.own_firm) and only when they were read after the BankID identity
was linked to the account: roles left from an earlier identity never count for a later one."""

from collections.abc import Sequence
from typing import Any, Final, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import db_message
from api.common.invariants.org_number import org_number_key, registration_number_key
from api.common.zod import js_trim
from api.company_lookup import repository
from api.company_lookup.engagements import is_ceased_company_status

# Bolagsverket's position codes (CompanyRoles positionTypes) whose holder represents the company and signs its name:
#
#   LE, OF      styrelseledamot, ordförande: the board represents the company and signs its name (ABL 8 kap. 35 §)
#   VD, EVD     verkställande direktör, also one outside the board (8 kap. 36 §)
#   VVD, EVVD   vice verkställande direktör, under the VD rules (8 kap. 28 §)
#   EFT         särskild firmatecknare outside the board (8 kap. 37 §)
#   LI          likvidator, in the board's and the VD's place (25 kap. 30 §)
#   BO, KP      bolagsman of a handelsbolag, komplementär of a kommanditbolag (HBL 2 kap. 17 §, 3 kap. 1 §)
#
# Not counted: styrelsesuppleant, revisor, kommanditdelägare (not behörig to represent the company, HBL 3 kap. 7 §), delgivningsmottagare,
# prokurist, likvidatorssuppleant and innehavare (a sole trader's firm has no business mailbox).
_SIGNATORY_POSITION_CODES: Final = frozenset({"LE", "OF", "VD", "EVD", "VVD", "EVVD", "EFT", "LI", "BO", "KP"})

# proven: one of the people is a firmatecknare of the number. not_signatory: none is, though at least one has register roles from a proven
# BankID login to read. no_bankid: none of them has a proven BankID login with roles read since it was linked.
type SignatoryProof = Literal["proven", "not_signatory", "no_bankid"]


def holds_signatory_position(roles: Any, org_number: str) -> bool:
  """Whether stored CompanyRoles list a position that signs for `org_number`: still held, in a company that has not ceased. `roles` is read
  straight from a jsonb column, so anything that is not a list lists nothing."""
  asked = org_number_key(org_number)
  if not asked or not isinstance(roles, list):
    return False

  def signs(role: Any) -> bool:
    if not isinstance(role, dict) or role.get("positionEnd") is not None:
      return False
    number, status, positions = role.get("companyRegistrationNumber"), role.get("companyStatus"), role.get("positionTypes")
    if not isinstance(number, str) or registration_number_key(number) != asked:
      return False
    if isinstance(status, str) and is_ceased_company_status(status):
      return False
    return isinstance(positions, list) and any(isinstance(code, str) and js_trim(code).upper() in _SIGNATORY_POSITION_CODES for code in positions)

  return any(signs(role) for role in roles)


async def bankid_signatory_proof(session: AsyncSession, user_ids: Sequence[str], org_number: str) -> SignatoryProof:
  """Whether any of `user_ids` is a firmatecknare of `org_number` by their own BankID. A failed read raises: not knowing is not a proof."""
  ids = list(dict.fromkeys(UUID(str(user_id)) for user_id in user_ids if user_id))
  if not ids:
    return "no_bankid"
  identities = await repository.bankid_links(session, ids)
  if identities.error is not None:
    raise RuntimeError(f"bankid identity read failed: {db_message(identities.error)}")
  enrichments = await repository.bankid_register_roles(session, ids)
  if enrichments.error is not None:
    raise RuntimeError(f"bankid enrichment read failed: {db_message(enrichments.error)}")

  linked_at = {row["user_id"]: row["linked_at"] for row in identities.rows if row["email_verified_at"] is not None}
  readable = [row for row in enrichments.rows if row["user_id"] in linked_at and row["updated_at"] >= linked_at[row["user_id"]]]
  if any(holds_signatory_position(row["company_roles"], org_number) for row in readable):
    return "proven"
  return "not_signatory" if readable else "no_bankid"
