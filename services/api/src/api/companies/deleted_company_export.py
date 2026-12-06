"""The export window of a deleted company (src/lib/company/deleted-company-export.ts, tenancy.api.06).

Stubs until tenancy ports the file (docs/port/manifest/stubs/auth.csv): GET /account/deleted-companies and its archive
route (api.users.deleted_companies, auth.api.04) call them. The shapes are the TS's, the dict keys its JSON.
"""

from dataclasses import dataclass
from typing import Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


class DeletedCompanyExport(TypedDict):
  id: str
  name: str
  # companies.archived_at, ISO timestamp.
  archivedAt: str
  # The last Swedish calendar day the archive can be downloaded, YYYY-MM-DD.
  exportUntil: str


@dataclass(frozen=True, slots=True)
class DeletedCompanyExportAccess:
  """`{ ok: true, company }`, `{ ok: false, reason: 'not_found' }` or `{ ok: false, reason: 'window_closed',
  exportUntil }`."""

  ok: bool
  company: DeletedCompanyExport | None = None
  reason: Literal["not_found", "window_closed"] | None = None
  export_until: str | None = None


async def list_deleted_company_exports(session: AsyncSession, user_id: UUID) -> list[DeletedCompanyExport]:
  """listDeletedCompanyExports: the deleted companies this person (owner or admin) may still download, window open,
  migration-reset sources left out, newest deletion first. Raises on a failed read."""
  raise PortStub("src/lib/company/deleted-company-export.ts:listDeletedCompanyExports")


async def authorize_deleted_company_export(session: AsyncSession, user_id: UUID, company_id: UUID) -> DeletedCompanyExportAccess:
  """authorizeDeletedCompanyExport: whether this person may download this deleted company's archive now. Raises on a
  failed read."""
  raise PortStub("src/lib/company/deleted-company-export.ts:authorizeDeletedCompanyExport")
