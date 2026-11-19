"""Revoke a PSD2 consent nobody holds any more (port of src/extensions/general/enable-banking/lib/session-revocation.ts,
ported early by banking.api.01).

The database claim commits before the provider HTTP call, so a new sharer cannot attach the consent between the
last-holder check and the external DELETE (auth's bank_session_revocation port holds the claim/finish RPCs). Each
RPC was its own committed call in the TS; here each runs in a savepoint and commits the caller's session. The caller
must first commit its own connection release.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.auth import bank_session_revocation as revocation
from api.open_banking import api_client


async def revoke_unused_session(session: AsyncSession, session_id: str) -> dict[str, Any]:
  """`{revoked: True}` once the provider deleted the session; `{revoked, reason}` when the claim was refused
  ('shared', 'in-progress', or 'already-revoked', which counts as revoked). Raises when the provider call or the
  completion fails."""
  async with session.begin_nested():
    claim: Any = await revocation.claim_bank_session_revocation(session, revocation.PROVIDER, session_id)
  await session.commit()
  if not isinstance(claim, dict):
    claim = {}  # `claim?.claimed`: a missing receipt is refused below, never an AttributeError
  if claim.get("claimed") is False:
    reason = claim.get("reason")
    return {"revoked": reason == "already-revoked", "reason": reason}
  if claim.get("claimed") is not True or not isinstance(claim.get("token"), str):
    raise RuntimeError("Bank session revocation claim missing")

  succeeded = False
  failure: BaseException | None = None
  try:
    await api_client.delete_session(session_id)
    succeeded = True
  except Exception as error:
    failure = error
  finish_error: BaseException | None = None
  finished = False
  try:
    async with session.begin_nested():
      finished = await revocation.finish_bank_session_revocation(session, revocation.PROVIDER, session_id, claim["token"], succeeded)
    await session.commit()
  except Exception as error:
    finish_error = error
  if not succeeded:
    raise failure or RuntimeError("Bank session revocation failed")
  if finish_error is not None:
    raise finish_error
  if finished is not True:
    raise RuntimeError("Bank session revocation completion changed")
  return {"revoked": True}
