"""The link_basis / link_evidence columns a writer spreads into the insert or update that creates a link, resolved
against the request it runs in: the pending operation being approved and the commit actor (port of
src/lib/links/stamp.ts). See link_basis for the vocabulary and the resolution rules."""

from collections.abc import Mapping
from typing import Any, NotRequired, TypedDict

from api.agent import commit_scope
from api.bookkeeping.actor_context import get_actor
from api.bookkeeping.link_basis import DoorLinkBasis, LinkBasisColumns, LinkScope, resolve_link_basis


def link_basis_columns(door: DoorLinkBasis, evidence: Mapping[str, Any] | None = None) -> LinkBasisColumns:
  actor = get_actor()
  scope = LinkScope(pending_operation_id=commit_scope.committing_operation_id(), actor_type=actor.type if actor is not None else None)
  return resolve_link_basis(door, evidence, scope)


class LinkBasisInput(TypedDict):
  """What a door passes down to a shared writer: its own basis and what it saw."""

  basis: DoorLinkBasis
  evidence: NotRequired[Mapping[str, Any] | None]


def link_basis_columns_for(given: LinkBasisInput) -> LinkBasisColumns:
  """linkBasisColumnsFor: link_basis_columns for a LinkBasisInput handed down by a caller."""
  return link_basis_columns(given["basis"], given.get("evidence"))
