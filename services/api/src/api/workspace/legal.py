"""Legal-document acceptance (src/lib/legal/acceptance.ts, workspace.api.02).

Stub until workspace ports it (docs/port/manifest/stubs/auth.csv). The real port records every accepted document at
its current version for the new account (legal_acceptances, method 'signup', company_id NULL), answers False on
self-hosted, and never raises: a failed write is logged with the user id and the signup goes on.
"""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def record_signup_acceptances(session: AsyncSession, user_id: UUID) -> bool:
  raise PortStub("src/lib/legal/acceptance.ts:recordSignupAcceptances")
