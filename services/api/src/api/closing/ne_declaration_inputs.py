"""What an enskild firma's owner enters for the NE-bilaga's sida 2, kept per räkenskapsår in ne_declaration_inputs
(src/lib/bokslut/enskild-firma/declaration-inputs.ts, closing.api.12).

Stub (PLAN 4.10) for platform.tests.09 (tests/pg/ne-declaration-inputs): closing.api.12 ports the module. The insert
and update policies' `updated_by = auth.uid()` (a write in the caller's own name only) has no RLS to live in, so it is
this door's: a `user_id` other than the session's acting user is refused.
"""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def save_ne_declaration_inputs(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, user_id: UUID, inputs: dict[str, Any]) -> dict[str, Any]:
  """declaration-inputs.ts saveNeDeclarationInputs: replace the räkenskapsår's inputs, in the caller's name;
  `{inputs, source: 'saved'}`."""
  raise PortStub("src/lib/bokslut/enskild-firma/declaration-inputs.ts:saveNeDeclarationInputs")
