"""Bankgiro Lookup through Connect (src/lib/payments/bankgiro-lookup.ts, banking.api.14): the name Bankgirot has registered
for a giro number, and the company's own giro numbers. Premium at the provider, so the whole feature is behind
FORTKNOX_OPENPAYMENTS_BANKGIRO_LOOKUP.

Stubs (PLAN 4.10) for GET /payments/creditor-lookup and /payments/giro-numbers (banking.api.10); the flag is real."""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub
from api.common.zod import js_trim
from api.settings import settings
from api.transactions.operation_context import OperationContext

_TS = "src/lib/payments/bankgiro-lookup.ts"


def bankgiro_lookup_enabled() -> bool:
  """bankgiroLookupEnabled: whether the premium lookups are switched on for this installation; read on every call."""
  return js_trim(settings.OPENPAYMENTS_BANKGIRO_LOOKUP) == "true"


async def bankgiro_lookup_open(ctx: OperationContext) -> bool:
  """bankgiroLookupOpen: the flag is on, a connector key is configured and the company is no sandbox."""
  raise PortStub(f"{_TS}:bankgiroLookupOpen")


async def lookup_creditor_name(ctx: OperationContext, input_: Mapping[str, Any]) -> dict[str, Any]:
  """lookupCreditorName over `{giro, type, ocr, invoiceRef}`: `{enabled: False}`, `{enabled, available: False, reason}`
  or `{enabled, available: True, creditorName, ocrValid, warnings}`."""
  raise PortStub(f"{_TS}:lookupCreditorName")


async def lookup_company_giro_numbers(ctx: OperationContext) -> dict[str, Any]:
  """lookupCompanyGiroNumbers: as lookup_creditor_name, with `giroNumbers` when available."""
  raise PortStub(f"{_TS}:lookupCompanyGiroNumbers")
