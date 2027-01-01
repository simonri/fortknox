"""Who reviews shared instructions before they are published, and the gate on the review queue (ports of
src/lib/agent-skills/reviewers.ts and reviewer-mfa.ts).

The queue (/skills/granskning and /community/submissions/**, /community/items/{slug}/approve) is the one operator interface: a
reviewer publishes texts to every company's AI, so their session must have passed a second factor (CASA 3.3.1), or they must
be BankID-linked (BankID is two-factor). Unlike the product-wide gate this applies on every deployment and ignores the
time-boxed mfa_exempt_until exemption. MFA stays optional for everyone else.
"""

from typing import Final

import structlog
from starlette.responses import JSONResponse

from api.auth.identity import identity_provider
from api.auth.schemas import UserInfo
from api.common.http import PRIVATE_NO_STORE_HEADERS
from api.settings import settings

log = structlog.get_logger("agent-skills/reviewers")

REVIEWER_MFA_REQUIRED: Final = {
  "code": "REVIEWER_MFA_REQUIRED",
  "message": (
    "Granskningen kräver inloggning med tvåfaktorsautentisering eller BankID. "
    + "Aktivera tvåfaktorsautentisering under Inställningar > Säkerhet och logga in igen."
  ),
  "message_en": (
    "The review queue requires signing in with two-factor authentication or BankID. "
    + "Turn on two-factor authentication under Settings > Security and sign in again."
  ),
}


def community_reviewer_ids() -> list[str]:
  """COMMUNITY_REVIEWER_USER_IDS, comma-separated user ids. Unset means nobody, so the review list is closed until someone is
  named."""
  return [id_.strip() for id_ in settings.COMMUNITY_REVIEWER_USER_IDS.split(",") if id_.strip()]


def is_community_reviewer(user_id: object) -> bool:
  return user_id is not None and str(user_id) in community_reviewer_ids()


async def reviewer_session_has_mfa(info: UserInfo | None) -> bool:
  """bankid_linked is read from the identity provider rather than the token's snapshot, so an unlinked BankID stops counting at
  once instead of at the next token refresh. Any failure counts as "no MFA" (fail closed)."""
  if info is None:
    return False
  if info.aal == "aal2":
    return True
  try:
    account = await identity_provider().get_user(info.sub)
  except Exception as err:
    log.warning("reviewer account could not be read", error=str(err))
    return False
  return account is not None and account.app_metadata.get("bankid_linked") is True


async def reviewer_access_error(user_id: object, info: UserInfo | None) -> JSONResponse | None:
  """404 for anyone who is not a reviewer (the queue's existence stays hidden), 403 with REVIEWER_MFA_REQUIRED for a reviewer
  whose session lacks MFA, None when the request may proceed."""
  if not is_community_reviewer(user_id):
    return JSONResponse({"error": {"code": "NOT_FOUND", "message": "Hittades inte.", "message_en": "Not found."}}, status_code=404)
  if not await reviewer_session_has_mfa(info):
    return JSONResponse({"error": REVIEWER_MFA_REQUIRED}, status_code=403, headers=PRIVATE_NO_STORE_HEADERS)
  return None
