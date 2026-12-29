"""Sealing a completed signing request (src/lib/signing/seal.ts): the signed PDF and the evidence package into the archive.
Stub until corporate.api.07 (PLAN 4.10)."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.logging import Logger


@dataclass(frozen=True, slots=True)
class SealedCopies:
  signed_document_id: str
  evidence_document_id: str


async def seal_signing_request(session: AsyncSession, request_id: str, log: Logger) -> SealedCopies | None:
  """sealSigningRequest: seals a completed request; None when there is nothing to seal (not completed, already sealed, or another seal
  won the race). Raises when it cannot. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/signing/seal.ts:sealSigningRequest")


async def ensure_sealed(session: AsyncSession, request: Mapping[str, Any], log: Logger) -> None:
  """ensureSealed: seals again a completed request whose seal never landed; `request` has id, status, completed_at,
  signed_document_id and evidence_document_id. A failure is logged, never raised. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/signing/seal.ts:ensureSealed")
