"""The POS sales capability as service functions, shared by the dashboard's routes and the operations (src/lib/pos-sales/service.ts).

Stub (PLAN 4.10): part 2 of webshops.api.06 ports the file. Needed by its routes (pos_endpoints).

Every function answers as pos_book_day.book_pos_sales_day does: `{ok: True, data[, created][, warnings]}`,
`{ok: True, dryRun: True, preview}` or `{ok: False, code[, details][, error]}`.
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.logging import Logger

type Outcome = dict[str, Any]


async def list_pos_connections(session: AsyncSession, company_id: UUID | str, *, include_ended: bool = False, log: Logger) -> Outcome:
  """listPosConnections: data {connections, available}, each with its resolved_settings and never its handle."""
  raise PortStub("src/lib/pos-sales/service.ts:listPosConnections")


async def list_available_pos_venues(session: AsyncSession, company_id: UUID | str, *, log: Logger) -> Outcome:
  """listAvailablePosVenues: data {venues, providers, org_number}."""
  raise PortStub("src/lib/pos-sales/service.ts:listAvailablePosVenues")


async def connect_pos_venue(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: Mapping[str, Any], *, dry_run: bool = False, log: Logger
) -> Outcome:
  """connectPosVenue: input provider, venue_ref, sync_from? (yesterday when left out); data {connection}."""
  raise PortStub("src/lib/pos-sales/service.ts:connectPosVenue")


async def disconnect_pos_connection(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: Mapping[str, Any], *, dry_run: bool = False, log: Logger
) -> Outcome:
  """disconnectPosConnection: input connection_id; data {connection_id, status}."""
  raise PortStub("src/lib/pos-sales/service.ts:disconnectPosConnection")


async def update_pos_sales_settings(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: Mapping[str, Any], *, dry_run: bool = False, log: Logger
) -> Outcome:
  """updatePosSalesSettings: input connection_id, settings (a patch); data {connection_id, settings, reevaluated_days}."""
  raise PortStub("src/lib/pos-sales/service.ts:updatePosSalesSettings")


async def list_pos_sales_days(session: AsyncSession, company_id: UUID | str, input_: Mapping[str, Any], *, log: Logger) -> Outcome:
  """listPosSalesDays: input from?, to?, status?, connection_id?, limit?, offset?; data {days, total}."""
  raise PortStub("src/lib/pos-sales/service.ts:listPosSalesDays")


async def get_pos_sales_day(session: AsyncSession, company_id: UUID | str, input_: Mapping[str, Any], *, log: Logger) -> Outcome:
  """getPosSalesDay: input day_id; data {day, connection, description, proposal, reasons, acknowledgeable}."""
  raise PortStub("src/lib/pos-sales/service.ts:getPosSalesDay")


async def fetch_pos_sales_days(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: Mapping[str, Any], *, dry_run: bool = False, log: Logger
) -> Outcome:
  """fetchPosSalesDays: input connection_id?, business_dates? (the regular plan when left out); data {results}."""
  raise PortStub("src/lib/pos-sales/service.ts:fetchPosSalesDays")
