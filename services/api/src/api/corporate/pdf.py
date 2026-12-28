"""The aktiebok, utdrag and aktiebrev as PDF (src/lib/bolaget/pdf.tsx, corporate.api.04).

Stubs for the routes of corporate.api.01, which land before the library."""

from typing import Any

from api.common.port_stub import PortStub


async def render_aktiebok_pdf(data: Any) -> bytes:
  """renderAktiebokPdf. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/pdf.tsx:renderAktiebokPdf")


async def render_holder_extract_pdf(data: Any) -> bytes:
  """renderHolderExtractPdf. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/pdf.tsx:renderHolderExtractPdf")


async def render_aktiebrev_pdf(data: Any) -> bytes:
  """renderAktiebrevPdf. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/pdf.tsx:renderAktiebrevPdf")
