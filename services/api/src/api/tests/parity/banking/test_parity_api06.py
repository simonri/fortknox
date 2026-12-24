"""banking.api.06 against Accounted (fixtures from docs/port/tools/parity/record_banking_api06.py): the supplier
pain.001 betalfil byte for byte (PLAN 4.6), the payee fingerprint and label, the Swish QR payload, and the feed-sync
cursor window. The bank-account payee fixture routes through salary's payeeAccountParts, faked with the TS function
while it is a stub (tests/banking/payments_fakes.py)."""

from decimal import Decimal
from typing import Any

import pytest
from api.money import from_double
from api.tests.banking import payments_fakes
from api.transactions.feed_sync import CursorWindowConnection, parse_backfill_from, resolve_window_start_ms
from api.transactions.payments.batch_service import payee_fingerprint
from api.transactions.payments.bg_lb import generate_supplier_bg_lb
from api.transactions.payments.pain001_supplier import generate_supplier_pain001
from api.transactions.payments.supplier_payee import format_payee_label
from api.transactions.payments.swish import build_swish_qr_payload


@pytest.fixture(autouse=True)
def _owner_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
  payments_fakes.install(monkeypatch)


def _pain001_args(args: list[Any]) -> list[Any]:
  debtor, payments, options = args
  py_debtor = {"name": debtor["name"], "org_number": debtor["orgNumber"], "iban": debtor["iban"], "bic": debtor["bic"]}
  for key in ("bankgiro", "city"):
    if key in debtor:
      py_debtor[key] = debtor[key]
  for key, ts_key in (("nordea_signer_id", "nordeaSignerId"), ("nordea_agreement_id", "nordeaAgreementId")):
    if ts_key in debtor:
      py_debtor[key] = debtor[ts_key]
  if debtor.get("swedbank"):
    py_debtor["swedbank"] = {"signer_id": debtor["swedbank"]["signerId"], "corporate_pay_id": debtor["swedbank"]["corporatePayId"]}
  py_payments = [
    {
      "payee": p["payee"],
      "payee_name": p["payeeName"],
      "amount": p["amount"],
      "payment_date": p["paymentDate"],
      "reference": p["reference"],
      **({"payee_city": p["payeeCity"]} if "payeeCity" in p else {}),
    }
    for p in payments
  ]
  return [py_debtor, py_payments, {"message_id": options["messageId"], "created_at": options["createdAt"]}]


def test_supplier_pain001_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(generate_supplier_pain001, parity_fixture("banking/supplier_pain001.expected.json.gz"), args=_pain001_args)


def test_supplier_pain001_bank_account_payees_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(generate_supplier_pain001, parity_fixture("banking/supplier_pain001_bank_account.expected.json.gz"), args=_pain001_args)


def test_supplier_pain001_bank_forms_match_ts(parity_fixture, assert_parity) -> None:
  """Danske Bank, Nordea and Swedbank ISO 2.0 at the f55bc8614 pin (record_banking_delta10.py)."""
  assert_parity(generate_supplier_pain001, parity_fixture("banking/supplier_pain001_banks.expected.json.gz"), args=_pain001_args)


def _bg_lb(sender: str, payments: list[dict[str, Any]], options: dict[str, str]) -> str:
  rows = [
    {"payee": p["payee"], "reference": p["reference"], "amount": p["amount"], "payment_date": p["paymentDate"], "payee_name": p["payeeName"]} for p in payments
  ]
  return generate_supplier_bg_lb(sender, rows, write_date=options["writeDate"])


def test_supplier_bg_lb_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_bg_lb, parity_fixture("banking/supplier_bg_lb.expected.json.gz"))


def test_payee_fingerprint_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(payee_fingerprint, parity_fixture("banking/payee_fingerprint.expected.json.gz"))


def test_format_payee_label_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(format_payee_label, parity_fixture("banking/format_payee_label.expected.json.gz"))


def test_swish_qr_payload_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(build_swish_qr_payload, parity_fixture("banking/swish_qr_payload.expected.json.gz"))


def _window_args(args: list[Any]) -> list[Any]:
  connection, overlap, now = args
  return [
    CursorWindowConnection(cursor=connection["cursor"], connected_at=connection["connectedAt"], created_at=connection["createdAt"]),
    float(overlap),
    float(now),
  ]


def _window_ms(connection: CursorWindowConnection, overlap: float, now: float) -> Decimal:
  """The epoch-ms number, as the harness compares numbers (Decimals)."""
  return from_double(resolve_window_start_ms(connection, overlap, now))


def test_resolve_window_start_ms_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_window_ms, parity_fixture("banking/resolve_window_start_ms.expected.json.gz"), args=_window_args)


def test_parse_backfill_from_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(parse_backfill_from, parity_fixture("banking/parse_backfill_from.expected.json.gz"))
