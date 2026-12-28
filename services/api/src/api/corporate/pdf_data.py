"""What the Bolaget documents print (src/lib/bolaget/pdf-data.ts, corporate.api.04).

Stubs for the routes of corporate.api.01, which land before the library."""

from collections.abc import Mapping
from typing import Any, TypedDict

from api.common.port_stub import PortStub


class PdfCompany(TypedDict):
  """The company as a Bolaget document prints it."""

  name: str
  org_number: str | None


def build_aktiebok_pdf_data(
  register: Any,
  roles: Any,
  company: PdfCompany,
  *,
  full_personnummer: Mapping[str, str] | None = None,
  generated_at: str,
) -> Any:
  """buildAktiebokPdfData. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/pdf-data.ts:buildAktiebokPdfData")


def build_holder_extract_data(
  register: Any, party_id: str, company: PdfCompany, *, full_personnummer: Mapping[str, str] | None = None, generated_at: str
) -> Any:
  """buildHolderExtractData: None when the party is no holder. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/pdf-data.ts:buildHolderExtractData")


def build_aktiebrev_data(
  event: Mapping[str, Any], register: Any, replay_on_issue: Any, roles: Any, company: PdfCompany, full_personnummer: Mapping[str, str] | None = None
) -> Any:
  """buildAktiebrevData: None when the entry has no aktiebrev to print. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/pdf-data.ts:buildAktiebrevData")
