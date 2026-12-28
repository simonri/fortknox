"""K10-underlag and the särskild förteckning as PDF (src/lib/bolaget/owner-tax/pdf.tsx, corporate.api.04).

Stubs for the routes of corporate.api.01, which land before the library."""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub


async def render_k10_underlag_pdf(data: Mapping[str, Any]) -> bytes:
  """renderK10UnderlagPdf: data {company, year, owner, generated_at}. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/owner-tax/pdf.tsx:renderK10UnderlagPdf")


async def render_special_list_pdf(data: Mapping[str, Any]) -> bytes:
  """renderSpecialListPdf: data {company, year, rows, generated_at}. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/owner-tax/pdf.tsx:renderSpecialListPdf")
