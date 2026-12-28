"""Verkliga huvudmän (LRVH 2017:631), derived from the aktiebok (src/lib/bolaget/beneficial-owners.ts, corporate.api.01 (part 2)).

Stubs for the routes of corporate.api.01, which land before the library."""

from collections.abc import Mapping
from typing import Any, Final, Literal, get_args

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.port_stub import PortStub

type BoControlKind = Literal["votes", "indirect", "agreement", "board_appointment", "other"]
BO_CONTROL_KINDS: Final[tuple[BoControlKind, ...]] = get_args(BoControlKind.__value__)


async def load_beneficial_owner_view(ctx: OperationContext, as_of: str | None = None) -> Any:
  """loadBeneficialOwnerView: The proposal and the assessments kept. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/beneficial-owners.ts:loadBeneficialOwnerView")


async def confirm_beneficial_owners(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """confirmBeneficialOwners: Records an assessment; input_ a BeneficialOwnersConfirmIn. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/beneficial-owners.ts:confirmBeneficialOwners")
