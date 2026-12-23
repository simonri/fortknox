"""The årsredovisning's signer roster from the roles (port of src/lib/bolaget/roster.ts, ported ahead by
bookkeeping.api.13): every ordinarie styrelseledamot (the chair included) in office, plus the VD when the VD is not
already a board member (ÅRL 2:7: the board and the VD sign; a suppleant does not). A person who is both signs once, as
board member. Pure.
"""

from collections.abc import Iterable, Mapping
from typing import Any, Literal, TypedDict

from api.common.zod import js_trim

type RosterRole = Literal["Styrelseledamot", "Styrelseordförande", "Verkställande direktör"]


class RosterCandidate(TypedDict):
  role: RosterRole
  signer_name: str


_SIGNING_ORDER: tuple[tuple[str, RosterRole], ...] = (
  ("styrelseordforande", "Styrelseordförande"),
  ("styrelseledamot", "Styrelseledamot"),
  ("vd", "Verkställande direktör"),
)


def roster_from_roles(roles: Mapping[str, Any], existing: Iterable[Mapping[str, Any]] = ()) -> list[RosterCandidate]:
  """`roles` is loadRoles' view ({roles: [{role, active, party: {kind, name} | None}]}), `existing` the signers already
  on the roster ({signer_name})."""
  taken = {js_trim(e["signer_name"]).lower() for e in existing}
  active = [r for r in roles["roles"] if r["active"] and (r.get("party") or {}).get("kind") != "company"]
  out: list[RosterCandidate] = []
  for role, label in _SIGNING_ORDER:
    for entry in active:
      name = js_trim((entry.get("party") or {}).get("name") or "") if entry["role"] == role else ""
      if name and name.lower() not in taken:
        taken.add(name.lower())
        out.append({"role": label, "signer_name": name})
  return out
