"""Sealing a completed signing request (src/lib/signing/seal.ts): the signed PDF and the evidence package into the archive.
Stub until corporate.api.07 (PLAN 4.10)."""

from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.logging import Logger


async def ensure_sealed(session: AsyncSession, request: Mapping[str, Any], log: Logger) -> None:
  """ensureSealed: seals again a completed request whose seal never landed; `request` has id, status, completed_at,
  signed_document_id and evidence_document_id. A failure is logged, never raised. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/signing/seal.ts:ensureSealed")
