"""Where a company's appointment of the platform as its ombud stands, in the states every surface shows
(src/lib/skatteverket/ombud-appointment.ts).

Nothing calls back when a company signs, and Skatteverket can take from minutes to hours before its ombudsregister lists the
grant. Until then the connection row says 'denied': a wait, not a failure. Only a grant that counted on this opt-in and no
longer does is one, marked 'withdrawn' by record_probe_result (connection_store.py)."""

from typing import Any, Literal, Protocol

type OmbudRole = Literal["lasombud", "moms_ombud"]
type OmbudRoleState = Literal["granted", "not_included", "withdrawn", "error"]
"""granted: in the register and counting; not_included: never granted on this opt-in; withdrawn: it counted and no longer
does; error: the last check could not ask Skatteverket."""

_ROLES: tuple[OmbudRole, ...] = ("lasombud", "moms_ombud")


class OmbudConnectionFacts(Protocol):
  @property
  def status(self) -> str: ...
  @property
  def lasombud_status(self) -> str: ...
  @property
  def moms_ombud_status(self) -> str: ...
  @property
  def last_probe_detail(self) -> dict[str, Any] | None: ...


def _stored_reason(connection: OmbudConnectionFacts, role: OmbudRole) -> Any:
  detail = (connection.last_probe_detail or {}).get(role)
  return detail.get("reason") if isinstance(detail, dict) else None


def _role_state(connection: OmbudConnectionFacts, role: OmbudRole) -> OmbudRoleState:
  status = connection.lasombud_status if role == "lasombud" else connection.moms_ombud_status
  if status == "granted":
    return "granted"
  if _stored_reason(connection, role) == "withdrawn":
    return "withdrawn"
  return "error" if status == "error" else "not_included"


def ombud_appointment(connection: OmbudConnectionFacts | None) -> dict[str, Any]:
  """`{state, predatesOptIn, roles?}`: 'none' (no opt-in, "Koppla från", or only a grant signed before the opt-in that no
  BankID proof lets count), 'waiting' (nothing registered on this opt-in yet), 'appointed' (at least one behörighet granted) or
  'withdrawn' (none now, and one was). `roles` comes with the last two."""
  if connection is None or connection.status == "revoked":
    return {"state": "none", "predatesOptIn": False}
  roles = {role: _role_state(connection, role) for role in _ROLES}
  predates_opt_in = any(_stored_reason(connection, role) == "predates_opt_in" for role in _ROLES)
  if "granted" in roles.values():
    return {"state": "appointed", "roles": roles, "predatesOptIn": predates_opt_in}
  if "withdrawn" in roles.values():
    return {"state": "withdrawn", "roles": roles, "predatesOptIn": predates_opt_in}
  return {"state": "none" if predates_opt_in else "waiting", "predatesOptIn": predates_opt_in}


def ombud_check_outcome(connection: OmbudConnectionFacts | None) -> Literal["granted", "waiting"]:
  """What the check on the return from signing tells the person. läsombud decides: the background reads run on it. Anything
  short of it is a wait the hourly ombud sync ends."""
  return "granted" if ombud_appointment(connection).get("roles", {}).get("lasombud") == "granted" else "waiting"
