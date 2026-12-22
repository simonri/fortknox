"""Pins the owner-value stubs reconciliation.api.01 put in skatteverket's package (RULINGS 2026-11-15 ruling 1) to their
TS source: src/lib/skatteverket/manual-verifikat-prefill.ts line 33 (`export const SKATTEKONTO_ACCOUNT = '1630'`) and
src/lib/skatteverket/skattekonto-link.ts lines 36-64 (SkattekontoLinkError: message, a stable code, the
rows holding the verifikat, name 'SkattekontoLinkError'). And reconciliation.api.05's in reports' package:
INVOICE_ENGINE_SOURCE_TYPES, src/lib/reports/invoice-register-coverage.ts lines 73-86."""

import typing

from api.reports.invoice_register_coverage import INVOICE_ENGINE_SOURCE_TYPES
from api.skatteverket import service as skatteverket
from api.skatteverket.service import SkattekontoLinkError


def test_skattekonto_account_is_1630() -> None:
  assert skatteverket.SKATTEKONTO_ACCOUNT == "1630"


def test_skattekonto_link_error_carries_message_and_code() -> None:
  err = SkattekontoLinkError("Transaktionen hittades inte.", "TRANSACTION_NOT_FOUND")
  assert (str(err), err.message, err.code, type(err).__name__) == (
    "Transaktionen hittades inte.",
    "Transaktionen hittades inte.",
    "TRANSACTION_NOT_FOUND",
    "SkattekontoLinkError",
  )
  assert err.linked_row_ids is None
  assert SkattekontoLinkError("redan kopplat", "ENTRY_ALREADY_LINKED", ["held-1"]).linked_row_ids == ["held-1"]
  codes = typing.get_args(skatteverket.SkattekontoLinkErrorCode.__value__)
  assert codes == (
    "TRANSACTION_NOT_FOUND",
    "ALREADY_BOOKED",
    "ROW_IGNORED",
    "ENTRY_NOT_FOUND",
    "ENTRY_ALREADY_LINKED",
    "INVALID_CANDIDATE",
    "WRONG_DIRECTION",
    "NOT_LINKED",
    "LINK_RACE",
    "LINK_IS_BOOKING",
  )


def test_invoice_engine_source_types() -> None:
  assert INVOICE_ENGINE_SOURCE_TYPES == (
    "invoice_created",
    "invoice_paid",
    "invoice_cash_payment",
    "credit_note",
    "reminder_fee",
    "rot_rut_payout",
    "rot_rut_reclaim",
    "customer_loss",
    "counterparty_setoff",
    "rot_rut_reclassification",
    "storno",
    "correction",
  )
