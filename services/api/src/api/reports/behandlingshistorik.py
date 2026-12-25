"""Behandlingshistorik (BFL 5 kap. 11 §, BFNAR 2013:2 p. 9.16), from src/lib/reports/behandlingshistorik.ts: who the actors are and
how its times read. The generator, its exports and its PDF are stubs until reports.api.03."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

_STOCKHOLM = ZoneInfo("Europe/Stockholm")


@dataclass(frozen=True, slots=True)
class ReportFile:
  buffer: bytes
  content_type: str
  filename: str


async def resolve_user_labels_from_profiles(session: AsyncSession, user_ids: Sequence[str], company_id: UUID | str) -> dict[str, str]:
  """resolveUserLabelsFromProfiles: each user's label (e-mail, else full name) by user id, for those that have one. A deleted account
  has none in `profiles`, so its id is looked up in rattelse_actor_names next: the name erasure kept for this company only (BFL 5
  kap. 5 §, 7 kap. 2 §)."""
  rows = await session.execute(
    text("""
      SELECT ids.id::text AS id,
             coalesce(nullif(p.email, ''), nullif(p.full_name, ''), nullif(r.email, ''), nullif(r.full_name, '')) AS label
      FROM unnest(CAST(:ids AS uuid[])) AS ids(id)
      LEFT JOIN profiles p ON p.id = ids.id
      LEFT JOIN rattelse_actor_names r ON r.user_id = ids.id AND r.company_id = CAST(:c AS uuid)
    """),
    {"ids": list(user_ids), "c": str(company_id)},
  )
  return {row.id: row.label for row in rows if row.label}


def format_stockholm_timestamp(iso: str) -> str:
  """formatStockholmTimestamp: '2026-08-21 10:15:03' in Swedish local time; the input when it is no timestamp."""
  try:
    at = datetime.fromisoformat(iso)
  except ValueError:
    return iso
  return (at if at.tzinfo else at.replace(tzinfo=UTC)).astimezone(_STOCKHOLM).strftime("%Y-%m-%d %H:%M:%S")


async def generate_behandlingshistorik(
  session: AsyncSession,
  company_id: UUID | str,
  *,
  period_id: UUID | str,
  from_date: str | None = None,
  to_date: str | None = None,
  categories: Sequence[str] | None = None,
  app_version: str | None = None,
) -> dict[str, Any] | None:
  """generateBehandlingshistorik: the BehandlingshistorikReport of a fiscal period or a range inside it (`events`: code, category,
  event, object, actor), None for a period that is not the company's. Actor labels come from
  resolve_user_labels_from_profiles."""
  raise PortStub("src/lib/reports/behandlingshistorik.ts:generateBehandlingshistorik")


async def build_behandlingshistorik_export(report: Mapping[str, Any], format_: Literal["csv", "xlsx"]) -> ReportFile:
  raise PortStub("src/lib/reports/behandlingshistorik.ts:buildBehandlingshistorikExport")


async def render_behandlingshistorik_pdf(report: Mapping[str, Any]) -> bytes:
  raise PortStub("src/lib/reports/behandlingshistorik-pdf-template.tsx:BehandlingshistorikPDF")
