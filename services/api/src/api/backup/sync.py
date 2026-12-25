"""One backup of a company to one destination (src/extensions/general/cloud-backup/lib/sync.ts). Stub (PLAN 4.10): ported
by import_export.api.06."""

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.backup.providers import CloudStorageProvider
from api.backup.types import CloudLastSync, CloudReauthReason
from api.common.port_stub import PortStub

type SyncFailureReason = Literal["not_connected", "needs_reauth", "archive_too_large", "upload_failed", "internal", "deferred"]


@dataclass(frozen=True, slots=True)
class SyncDone:
  last_sync: CloudLastSync
  web_view_link: str
  uploaded_count: int
  skipped_count: int


@dataclass(frozen=True, slots=True)
class SyncFailed:
  """'deferred' is no failure: `start_deadline` passed between two files, the finished ones are kept, and the next run
  goes on from there."""

  reason: SyncFailureReason
  message: str
  size_bytes: int | None = None
  size_limit_bytes: int | None = None
  reauth_reason: CloudReauthReason | None = None


async def perform_sync(
  session: AsyncSession,
  *,
  company_id: UUID,
  user_id: UUID,
  origin: str,
  provider: CloudStorageProvider,
  include_documents: bool,
  allow_document_fallback: bool = False,
  start_deadline: int | None = None,
) -> SyncDone | SyncFailed:
  """performSync: build the company's archives and upload those that changed. `allow_document_fallback` builds a file over
  the size limit without its documents instead of failing. No file is started after `start_deadline` (epoch ms)."""
  raise PortStub("src/extensions/general/cloud-backup/lib/sync.ts:performSync")
