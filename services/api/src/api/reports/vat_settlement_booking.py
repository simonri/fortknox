"""The momsredovisning's booking (lib/reports/vat-settlement-booking.ts, reports.api.09).

Typed stub: the two gates the dashboard door (POST /bookkeeping/journal-entries with a vat_settlement_period) calls,
added by bookkeeping.delta.04 (stubs/bookkeeping.csv), and the booking itself, added by assets.tests.02
(stubs/assets.csv). The reports module replaces them with the port.
"""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub


async def gate_reviewed_vat_settlement(ctx: Any, period: Mapping[str, Any]) -> dict[str, Any]:
  """gateReviewedVatSettlement: `{ok: True, sourceId}`, or the Failure (`{ok: False, code, details}`) of a period
  already settled or a räkenskapsår that is not the company's."""
  raise PortStub("src/lib/reports/vat-settlement-booking.ts:gateReviewedVatSettlement")


async def reviewed_vat_settlement_race_lost(ctx: Any, err: BaseException, source_id: str) -> dict[str, Any] | None:
  """reviewedVatSettlementRaceLost: the Failure of a reviewed settlement that lost the race on the live-unique index,
  None for any other failure."""
  raise PortStub("src/lib/reports/vat-settlement-booking.ts:reviewedVatSettlementRaceLost")


def vat_settlement_source_id(company_id: str, period: Mapping[str, Any]) -> str:
  """vatSettlementSourceId: the deterministic source_id a period's settlement verifikat is keyed on (read by the
  needs_stub cases of the dashboard door's tests)."""
  raise PortStub("src/lib/reports/vat-settlement-booking.ts:vatSettlementSourceId")


async def book_vat_settlement(ctx: Any, input_: Mapping[str, Any], *, dry_run: bool = False) -> Any:
  """bookVatSettlement: `input_` is `{period_type, year, period}` (and the reviewed fingerprint). An operation outcome with
  attributes, as create_skattekonto_transfer_draft's: ok with `data` (journal_entry_id, voucher_series, voucher_number,
  entry_date, period_label, filed_net, rounding_amount), or a failure's `code`."""
  raise PortStub("src/lib/reports/vat-settlement-booking.ts:bookVatSettlement")
