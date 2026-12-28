"""Wise's transaction history and balance statement CSV (port of their cases in
src/lib/import/bank-file/__tests__/parser.test.ts)."""

from decimal import Decimal
from typing import Any

import pytest
from api.sie.bank_file import formats
from api.sie.bank_file.parser import generate_external_id, parse_bank_file
from api.sie.bank_file.types import BankFileParseResult, ParsedBankTransaction
from api.tests.import_export import parser_fakes

HISTORY_HEADER = (
  'ID,Status,Direction,"Created on","Finished on","Source fee amount","Source fee currency","Target fee amount","Target fee currency","Source name",'
  + '"Source amount (after fees)","Source currency","Target name","Target amount (after fees)","Target currency","Exchange rate",Reference,Batch,"Created by",'
  + "Category,Note"
)
USD_IN = (
  'TRANSFER-2247230173,COMPLETED,IN,"2026-07-13 13:39:01","2026-07-13 13:39:08",,,,,"Example Payer Ltd",2500.0,USD,"Exempelbolaget AB",2500.0,USD,1,'
  + 'Facilitation,,,"Money added",'
)
HISTORY_CSV = "\n".join(
  [
    HISTORY_HEADER,
    USD_IN,
    'TRANSFER-2214309703,COMPLETED,IN,"2026-06-26 20:53:33","2026-06-26 20:54:14",2.20,SEK,,,"Exempelbolaget AB",200.0,SEK,"Exempelbolaget AB",200.0,SEK,1.0,,,'
    + '"Erik Exempel","Money added",',
    'PLAN_ORDER-28688820,COMPLETED,OUT,"2026-06-24 06:13:45","2026-06-24 06:41:51",,,,,,520.00,SEK,TransferWise,520.00,SEK,1.00000000,28688820,,'
    + '"Erik Exempel",General,',
    'TRANSFER-2208605608,COMPLETED,IN,"2026-06-24 06:13:45","2026-06-24 06:41:50",0.00,SEK,,,"Exempelbolaget AB",520.0,SEK,"Exempelbolaget AB",520.0,SEK,1.0,'
    + 'invoice-28688820,,"Erik Exempel","Money added",',
  ]
)
STATEMENT_HEADER = (
  '"TransferWise ID",Date,Amount,Currency,Description,"Payment Reference","Running Balance","Exchange From","Exchange To","Exchange Rate","Payer Name",'
  + '"Payee Name","Payee Account Number",Merchant,"Card Last Four Digits","Card Holder Full Name",Attachment,Note,"Total fees"'
)


def _history_row(**cells: str) -> str:
  row = {
    "id": "TRANSFER-1",
    "status": "COMPLETED",
    "direction": "IN",
    "created": "2026-06-01 10:00:00",
    "finished": "2026-06-01 10:00:00",
    "fee": "",
    "fee_currency": "",
    "target_fee": "",
    "target_fee_currency": "",
    "payer": "X",
    "source": "100.0",
    "source_currency": "SEK",
    "payee": "Y",
    "target": "100.0",
    "target_currency": "SEK",
    "rate": "1",
    "reference": "",
    "batch": "",
    "by": "",
    "category": "General",
    "note": "",
    **cells,
  }
  return ",".join(row.values())


def _statement_row(**cells: str) -> str:
  row = {
    "id": "TRANSFER-100",
    "date": "01/08/2026",
    "amount": "1250.50",
    "currency": "SEK",
    "description": "Received money from Example AB",
    "reference": "INV-100",
    "balance": "5000.50",
    "exchange_from": "",
    "exchange_to": "",
    "exchange_rate": "",
    "payer": "Example AB",
    "payee": "",
    "payee_account": "",
    "merchant": "",
    "card": "",
    "card_holder": "",
    "attachment": "",
    "note": "",
    "total_fees": "0",
    **cells,
  }
  return ",".join(row.values())


STATEMENT_ROWS = [
  _statement_row(),
  _statement_row(
    id="CARD-200", date="02-08-2026", amount="-49.90", description="", reference="", balance="4950.60", payer="", merchant="Corner Shop", note="Lunch"
  ),
  _statement_row(
    id="FEE-TRANSFER-300",
    date="03.08.2026",
    amount="-2.20",
    description="Wise Charges for: TRANSFER-300",
    reference="",
    balance="4948.40",
    payer="",
    payee="Wise",
  ),
  _statement_row(
    id="TRANSFER-300",
    date="2026-08-04",
    amount="-100",
    description="Sent money to Supplier AB",
    reference="BILL-300",
    balance="4848.40",
    payer="",
    payee="Supplier AB",
    total_fees="0.35",
  ),
]


@pytest.fixture(autouse=True)
def _ported_formats(monkeypatch: pytest.MonkeyPatch) -> None:
  parser_fakes.leave_stubs_out(monkeypatch)


def _history(*rows: str) -> BankFileParseResult:
  result = parse_bank_file("\n".join([HISTORY_HEADER, *rows]), "wise.csv")
  assert result["format"] == "wise"
  return result


def _statement(*rows: str) -> BankFileParseResult:
  result = parse_bank_file("\n".join([STATEMENT_HEADER, *rows]), "statement.csv")
  assert result["format"] == "wise_statement"
  return result


def _by_id(result: BankFileParseResult) -> dict[str | None, dict[str, Any]]:
  return {tx.get("raw_line"): dict(tx) for tx in result["transactions"]}


def _picked(tx: dict[str, Any], *keys: str) -> tuple[Any, ...]:
  return tuple(tx[key] for key in keys)


def _detected(content: str) -> str | None:
  found = formats.detect_file_format(content, "export.csv")
  return found.id if found else None


class TestTransactionHistory:
  def test_is_known_by_its_header(self) -> None:
    assert _detected(HISTORY_CSV) == "wise"

  def test_signs_by_direction_in_the_currency_that_moved(self) -> None:
    rows = _by_id(parse_bank_file(HISTORY_CSV, "wise.csv"))
    assert _picked(rows["TRANSFER-2247230173"], "amount", "currency", "date") == (2500, "USD", "2026-07-13")
    out = rows["PLAN_ORDER-28688820"]
    assert _picked(out, "amount", "currency", "date", "counterparty") == (-520, "SEK", "2026-06-24", "TransferWise")

  def test_books_a_fee_as_a_row_of_its_own(self) -> None:
    rows = _by_id(parse_bank_file(HISTORY_CSV, "wise.csv"))
    fee = rows["TRANSFER-2214309703-fee"]
    assert _picked(fee, "amount", "currency", "description") == (Decimal("-2.2"), "SEK", "Wise avgift (Exempelbolaget AB)")
    # Four movements and one fee: a fee of 0.00 is no row.
    assert len(rows) == 5
    assert "TRANSFER-2208605608-fee" not in rows

  def test_books_both_sides_fees(self) -> None:
    result = _history(_history_row(fee="1.50", fee_currency="SEK", target_fee="0.25", target_fee_currency="EUR"))
    assert [_picked(dict(tx), "raw_line", "amount", "currency") for tx in result["transactions"]] == [
      ("TRANSFER-1", 100, "SEK"),
      ("TRANSFER-1-fee", Decimal("-1.5"), "SEK"),
      ("TRANSFER-1-tgtfee", Decimal("-0.25"), "EUR"),
    ]

  def test_keys_the_external_id_on_wises_id_fees_too(self) -> None:
    ids = [generate_external_id(tx, "wise", row) for row, tx in enumerate(parse_bank_file(HISTORY_CSV, "wise.csv")["transactions"])]
    assert ids[0] == "wise_TRANSFER-2247230173"
    assert "wise_TRANSFER-2214309703-fee" in ids

  def test_skips_a_row_that_is_not_completed(self) -> None:
    result = _history(_history_row(id="TRANSFER-9", status="CANCELLED"), USD_IN)
    assert list(_by_id(result)) == ["TRANSFER-2247230173"]
    assert result["stats"]["skipped_rows"] == 1
    assert result["issues"] == [{"row": 2, "message": 'Wise row TRANSFER-9 has unsupported status "CANCELLED"; skipped', "severity": "warning"}]

  def test_skips_an_unknown_direction_and_keeps_the_other_rows(self) -> None:
    result = _history(_history_row(id="PLAN_ORDER-9", direction="NEUTRAL", source_currency="USD"), _history_row(id="TRANSFER-2"))
    assert list(_by_id(result)) == ["TRANSFER-2"]
    assert result["stats"]["skipped_rows"] == 1
    assert result["issues"] == [{"row": 2, "message": 'Wise row PLAN_ORDER-9 has unsupported Direction "NEUTRAL"; skipped', "severity": "error"}]

  @pytest.mark.parametrize(
    ("cells", "message", "severity"),
    [
      (
        {"direction": "OUT", "source_currency": "USD", "target": "900"},
        "Cross-currency Wise row TRANSFER-1 (USD to SEK) requires per-currency balance statements; skipped",
        "error",
      ),
      ({"status": "REFUNDED"}, 'Wise row TRANSFER-1 has unsupported status "REFUNDED"; skipped', "error"),
      ({"status": ""}, 'Wise row TRANSFER-1 has unsupported status "blank"; skipped', "error"),
      ({"source": "12abc", "target": "12abc"}, "Invalid amount on TRANSFER-1", "warning"),
      ({"target_currency": ""}, "Missing/invalid currency on TRANSFER-1", "warning"),
    ],
    ids=["a conversion", "a refund", "a blank status", "a partly numeric amount", "no currency"],
  )
  def test_reads_no_transaction_and_says_why(self, cells: dict[str, str], message: str, severity: str) -> None:
    result = _history(_history_row(**cells))
    assert (result["transactions"], result["stats"]["skipped_rows"]) == ([], 1)
    assert result["issues"] == [{"row": 2, "message": message, "severity": severity}]

  def test_a_fee_without_a_currency_is_not_taken_to_be_in_the_movements(self) -> None:
    result = _history(_history_row(fee="2.20"))
    assert list(_by_id(result)) == ["TRANSFER-1"]
    assert result["stats"]["skipped_rows"] == 0
    assert result["issues"] == [{"row": 2, "message": "Fee on TRANSFER-1 has no currency; skipped", "severity": "warning"}]


class TestBalanceStatement:
  def test_is_known_by_its_header(self) -> None:
    assert _detected("\n".join([STATEMENT_HEADER, *STATEMENT_ROWS])) == "wise_statement"

  def test_reads_movements_balances_counterparties_notes_and_dates(self) -> None:
    result = _statement(*STATEMENT_ROWS)
    rows = _by_id(result)
    assert rows["TRANSFER-100"] == {
      "date": "2026-08-01",
      "description": "Received money from Example AB",
      "amount": Decimal("1250.5"),
      "currency": "SEK",
      "balance": Decimal("5000.5"),
      "reference": "INV-100",
      "counterparty": "Example AB",
      "raw_line": "TRANSFER-100",
    }
    card = _picked(rows["CARD-200"], "date", "amount", "description", "counterparty")
    assert card == ("2026-08-02", Decimal("-49.9"), "Corner Shop - Lunch", "Corner Shop")
    assert _picked(rows["FEE-TRANSFER-300"], "date", "amount", "counterparty") == ("2026-08-03", Decimal("-2.2"), "Wise")
    assert rows["TRANSFER-300"]["description"] == "Sent money to Supplier AB - Wise avgift: 0.35 SEK"
    assert (result["date_from"], result["date_to"]) == ("2026-08-01", "2026-08-04")
    assert result["stats"] == {
      "total_rows": 4,
      "parsed_rows": 4,
      "skipped_rows": 0,
      "total_income": Decimal("1250.5"),
      "total_expenses": Decimal("-152.1"),
    }

  def test_books_a_fee_only_where_the_file_has_a_row_for_it(self) -> None:
    amounts = [tx["amount"] for tx in _statement(*STATEMENT_ROWS)["transactions"]]
    assert amounts == [Decimal(amount) for amount in ("1250.5", "-49.9", "-2.2", "-100")]

  def test_gives_a_movement_the_same_external_id_as_the_history(self) -> None:
    [statement] = _statement(_statement_row(id="TRANSFER-2247230173", currency="USD", amount="2500", balance="5000"))["transactions"]
    [history] = _history(USD_IN)["transactions"]
    assert generate_external_id(statement, "wise_statement", 0) == generate_external_id(history, "wise", 0) == "wise_TRANSFER-2247230173"

  def test_keeps_a_conversions_legs_apart_by_currency(self) -> None:
    def leg(currency: str) -> ParsedBankTransaction:
      row = _statement_row(id="PLAN_ORDER-9", currency=currency, exchange_from="100 USD", exchange_to="900 SEK", exchange_rate="9")
      return _statement(row)["transactions"][0]

    ids = [generate_external_id(leg(currency), "wise_statement", 0) for currency in ("SEK", "USD")]
    assert ids == ["wise_PLAN_ORDER-9:SEK", "wise_PLAN_ORDER-9:USD"]

  def test_blocks_a_movement_that_is_there_twice(self) -> None:
    result = _statement(_statement_row(), _statement_row())
    assert (len(result["transactions"]), result["stats"]["skipped_rows"]) == (1, 1)
    assert result["issues"] == [{"row": 3, "message": "Duplicate Wise movement ID TRANSFER-100; skipped", "severity": "error"}]

  @pytest.mark.parametrize("rows", [STATEMENT_ROWS, STATEMENT_ROWS[::-1]], ids=["oldest first", "newest first"])
  def test_fees_inside_the_amount_break_no_balance(self, rows: list[str]) -> None:
    result = _statement(*rows)
    assert (len(result["transactions"]), result["issues"]) == (4, [])

  def test_warns_when_the_balance_moves_by_more_than_the_amount(self) -> None:
    result = _statement(
      _statement_row(id="IN-1", amount="100", balance="1100"),
      _statement_row(id="OUT-2", date="02/08/2026", amount="-50", balance="1049.65", total_fees="0.35"),
    )
    assert len(result["transactions"]) == 2
    [issue] = result["issues"]
    assert (issue["row"], issue["severity"]) == (3, "warning")
    assert issue["message"].startswith("Running balance break at OUT-2: ")

  def test_skips_a_malformed_movement_but_not_one_with_a_malformed_balance_or_fee(self) -> None:
    result = _statement(_statement_row(id="BAD-AMOUNT", amount="12abc"), _statement_row(id="GOOD", balance="not-a-balance", total_fees="fee?"))
    assert (list(_by_id(result)), result["stats"]["skipped_rows"]) == (["GOOD"], 1)
    messages = ["Invalid amount on BAD-AMOUNT", "Invalid running balance on GOOD", "Invalid total fees on GOOD"]
    assert [issue["message"] for issue in result["issues"]] == messages
