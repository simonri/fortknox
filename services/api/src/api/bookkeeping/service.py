"""Bookkeeping services. Stubs for the parts other modules need before bookkeeping is ported (PLAN 4.10)."""

from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


@dataclass(frozen=True, slots=True)
class AuditLogFilters:
  action: str | None = None
  table_name: str | None = None
  record_id: str | None = None
  from_date: str | None = None
  to_date: str | None = None
  page: int | None = None
  page_size: int | None = None
  # Full exports can skip the expensive exact count and stop on a short page.
  include_count: bool | None = None


async def get_audit_log(session: AsyncSession, company_id: UUID, filters: AuditLogFilters) -> tuple[list[dict[str, Any]], int]:
  """Paginated audit log entries for a company, newest first: (rows, exact count)."""
  raise PortStub("src/lib/core/audit/audit-service.ts:getAuditLog")


# Same-origin storage proxy (lib/core/documents/storage-proxy.ts). The constants are data the route serves; the
# functions resolve the proxied path back to the upstream object URL and are bookkeeping's to port (the S3 form of
# Supabase's signed object URLs is decided there).
STORAGE_PROXY_ROUTE = "/storage"
OPAQUE_DOCUMENT_CSP = "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data: blob:"


@dataclass(frozen=True, slots=True)
class StorageProxyResolution:
  ok: bool
  url: str | None = None
  reason: Literal["unsupported_path", "missing_token", "storage_unconfigured"] | None = None


def inline_safe_mime_type(mime_type: str | None) -> str | None:
  """Canonical form of `mime_type` when it is natively inline-safe (PDF, raster images), else None."""
  raise PortStub("src/lib/core/documents/storage-proxy.ts:inlineSafeMimeType")


def document_key_from_proxy_path(object_path: str) -> str | None:
  """The documents-bucket object key behind a proxied download path, decoded; None for anything else."""
  raise PortStub("src/lib/core/documents/storage-proxy.ts:documentKeyFromProxyPath")


def resolve_upstream_storage_url(object_path: str, query: list[tuple[str, str]]) -> StorageProxyResolution:
  """The upstream object URL for a proxied (still percent-encoded) path and its query. Fails closed."""
  raise PortStub("src/lib/core/documents/storage-proxy.ts:resolveUpstreamStorageUrl")


async def read_body_with_cap(chunks: Any, max_bytes: int) -> bytes | None:
  """Read an async iterator of body chunks, None as soon as it exceeds max_bytes."""
  raise PortStub("src/lib/core/documents/storage-proxy.ts:readBodyWithCap")


def count_calendar_months(period_start: str, period_end: str) -> int:
  """Calendar months a period touches, both ends inclusive."""
  raise PortStub("src/lib/bookkeeping/accruals/compute.ts:countCalendarMonths")


def standard_voucher_series_map() -> dict[str, str]:
  """STANDARD_VOUCHER_SERIES_MAP: the preset voucher series per journal_entries.source_type."""
  raise PortStub("src/lib/bookkeeping/voucher-series-resolver.ts:STANDARD_VOUCHER_SERIES_MAP")
