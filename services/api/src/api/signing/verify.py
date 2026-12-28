"""The public check behind /verifiera (src/lib/signing/verify.ts): whether a file is a copy that was signed here. Stub until
corporate.api.07 (PLAN 4.10)."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def verify_signed_file(session: AsyncSession, sha256: str) -> dict[str, Any] | None:
  """verifySignedFile: {match, title, company_name, completed_at, signers} of the completed request whose signed copy or
  original has this SHA-256; None when there is none. Never a personnummer, an email or an id. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/signing/verify.ts:verifySignedFile")
