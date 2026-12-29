"""How an SIE import's file came in and where its original is kept (port of src/lib/import/sie-arrival.ts).

The arrival's reference is the import: an identical retry gets the same job and so the same arrival, and a later import of
the same file is a new delivery. The original is not stored again, the arrival points at the archived object. Nothing here
can fail the import."""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, TypedDict
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import error_message
from api.documents.arrivals import SIE_FILES_BUCKET, ArrivalActor, record_arrival

log = structlog.get_logger("import/sie-arrival")


class SIEArrivalDoor(TypedDict):
  """The door the file came through, as its submitter knows it."""

  source: Literal["sie", "migration"]
  fetchedBy: ArrivalActor
  via: Literal["app", "partner_api", "mcp", "provider_migration"]


@dataclass(frozen=True, slots=True)
class SIEArchivedOriginal:
  format: Literal["original_bytes", "provided_text"]
  """The file as uploaded, or the text an agent or a provider sent."""
  path: str
  sha256: str
  size: int
  mime: str


def app_sie_arrival_door(user_id: UUID | str) -> SIEArrivalDoor:
  """The dashboard's and the onboarding's upload, by the signed-in user."""
  return {"source": "sie", "fetchedBy": {"type": "user", "user_id": str(user_id)}, "via": "app"}


async def record_sie_import_arrival(
  session: AsyncSession,
  company_id: UUID | str,
  import_id: UUID | str,
  *,
  filename: str,
  file_hash: str,
  fiscal_year: dict[str, Any] | None,
  original: SIEArchivedOriginal,
  door: SIEArrivalDoor,
) -> None:
  try:
    await record_arrival(
      session,
      {
        "company_id": str(company_id),
        "source": door["source"],
        "source_ref": str(import_id),
        "received_at": datetime.now(UTC),
        "fetched_by": door["fetchedBy"],
        "source_meta": {
          "kind": "sie",
          "via": door["via"],
          "sie_import_id": str(import_id),
          "filename": filename,
          "file_hash": file_hash,
          "original_format": original.format,
          "fiscal_year_start": (fiscal_year or {}).get("start"),
          "fiscal_year_end": (fiscal_year or {}).get("end"),
        },
        "original_ref": {
          "bucket": SIE_FILES_BUCKET,
          "path": original.path,
          "sha256": original.sha256,
          "mime": original.mime,
          "size": original.size,
        },
      },
    )
  except Exception as error:
    log.warning("SIE import arrival could not be recorded", companyId=str(company_id), entityId=str(import_id), reason=error_message(error))
