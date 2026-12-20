"""Voucher shapes for the verifikat list's Belopp (crm#1280), src/lib/bookkeeping/__tests__/voucher-display-amount.shapes.ts
at f55bc8614: shared by the helper's unit test (voucher-display-amount.test.ts, bookkeeping.api.16) and the pg test of its
SQL mirror verifikat_display_amounts (verifikat-list-amount-sort.pg.test.ts, bookkeeping.tests.07), that the list's amount
sorts order by.

Both must give `expected` for every shape, so the number on screen and the sort order cannot drift apart. Add a shape here
when the rule in api.bookkeeping.voucher_display_amount changes.
"""

from dataclasses import dataclass
from decimal import Decimal

from api.bookkeeping.voucher_display_amount import VoucherDisplayAmount

# (account, debit, credit); the amounts are strings where the TS reads numeric strings.
type ShapeLine = tuple[str, int | str, int | str]


@dataclass(frozen=True, slots=True)
class VoucherShape:
  name: str
  source_type: str
  lines: tuple[ShapeLine, ...]
  expected: VoucherDisplayAmount
  # Cash-account ledgers outside 19xx the company keeps (cash_accounts.ledger_account).
  extra_money_accounts: frozenset[str] = frozenset()


# A bank payment of an EU service, reverse charge at 25 %, gross method.
REVERSE_CHARGE_BANK_PAYMENT: tuple[ShapeLine, ...] = (
  ("2645", 50, 0),
  ("2614", 0, 50),
  ("4535", 200, 0),
  ("4598", 0, 200),
  ("6540", 200, 0),
  ("1930", 0, 200),
)

PROVIDER_BALANCE_PAYMENT: tuple[ShapeLine, ...] = (
  ("2645", 50, 0),
  ("2614", 0, 50),
  ("6540", 200, 0),
  ("1686", 0, 200),
)

VOUCHER_SHAPES: tuple[VoucherShape, ...] = (
  VoucherShape(
    name="reverse-charge bank payment",
    source_type="bank_transaction",
    lines=REVERSE_CHARGE_BANK_PAYMENT,
    expected=VoucherDisplayAmount(amount=Decimal(200), debit_total=Decimal(450), basis="money"),
  ),
  VoucherShape(
    name="storno of the reverse-charge bank payment",
    source_type="storno",
    lines=tuple((account, credit, debit) for account, debit, credit in REVERSE_CHARGE_BANK_PAYMENT),
    expected=VoucherDisplayAmount(amount=Decimal(200), debit_total=Decimal(450), basis="money"),
  ),
  VoucherShape(
    name="plain sale paid to the bank",
    source_type="bank_transaction",
    lines=(
      ("1930", 1250, 0),
      ("3001", 0, 1000),
      ("2611", 0, 250),
    ),
    expected=VoucherDisplayAmount(amount=Decimal(1250), debit_total=Decimal(1250), basis="money"),
  ),
  VoucherShape(
    name="salary payment (net pay left the bank)",
    source_type="salary_payment",
    lines=(
      ("7010", 30000, 0),
      ("7510", 9426, 0),
      ("2710", 0, 7000),
      ("2731", 0, 9426),
      ("1930", 0, 23000),
    ),
    expected=VoucherDisplayAmount(amount=Decimal(23000), debit_total=Decimal(39426), basis="money"),
  ),
  VoucherShape(
    name="card payout (receivable on the opposite side)",
    source_type="bank_transaction",
    lines=(
      ("1930", 970, 0),
      ("6570", 30, 0),
      ("1580", 0, 1000),
    ),
    expected=VoucherDisplayAmount(amount=Decimal(970), debit_total=Decimal(1000), basis="money"),
  ),
  VoucherShape(
    name="manual voucher without a money line",
    source_type="manual",
    lines=(
      ("2645", 50, 0),
      ("2614", 0, 50),
      ("6540", 200, 0),
      ("2440", 0, 200),
    ),
    expected=VoucherDisplayAmount(amount=Decimal(250), debit_total=Decimal(250), basis="total"),
  ),
  VoucherShape(
    name="transfer between two 19xx accounts",
    source_type="bank_transaction",
    lines=(
      ("1940", 5000, 0),
      ("1930", 0, 5000),
    ),
    expected=VoucherDisplayAmount(amount=Decimal(5000), debit_total=Decimal(5000), basis="total"),
  ),
  VoucherShape(
    name="sale split over two 19xx accounts",
    source_type="bank_transaction",
    lines=(
      ("1930", 600, 0),
      ("1910", 400, 0),
      ("3001", 0, 800),
      ("2611", 0, 200),
    ),
    expected=VoucherDisplayAmount(amount=Decimal(1000), debit_total=Decimal(1000), basis="total"),
  ),
  VoucherShape(
    name="POS day: card receivable plus cash on the same side",
    source_type="manual",
    lines=(
      ("1580", 9000, 0),
      ("1910", 1000, 0),
      ("3001", 0, 8000),
      ("2611", 0, 2000),
    ),
    expected=VoucherDisplayAmount(amount=Decimal(10000), debit_total=Decimal(10000), basis="total"),
  ),
  VoucherShape(
    name="ROT invoice paid partly by the customer, partly by Skatteverket",
    source_type="invoice_cash_payment",
    lines=(
      ("1513", 5000, 0),
      ("1930", 5000, 0),
      ("3001", 0, 8000),
      ("2611", 0, 2000),
    ),
    expected=VoucherDisplayAmount(amount=Decimal(10000), debit_total=Decimal(10000), basis="total"),
  ),
  VoucherShape(
    name="payment drawn partly from the skattekonto",
    source_type="manual",
    lines=(
      ("2710", 7000, 0),
      ("2731", 9000, 0),
      ("1630", 0, 4000),
      ("1930", 0, 12000),
    ),
    expected=VoucherDisplayAmount(amount=Decimal(16000), debit_total=Decimal(16000), basis="total"),
  ),
  VoucherShape(
    name="payment to the skattekonto (asset on the opposite side)",
    source_type="bank_transaction",
    lines=(
      ("1630", 16000, 0),
      ("1930", 0, 16000),
    ),
    expected=VoucherDisplayAmount(amount=Decimal(16000), debit_total=Decimal(16000), basis="money"),
  ),
  VoucherShape(
    name="opening balance",
    source_type="opening_balance",
    lines=(
      ("1930", 40000, 0),
      ("1510", 10000, 0),
      ("2081", 0, 25000),
      ("2099", 0, 25000),
    ),
    expected=VoucherDisplayAmount(amount=Decimal(50000), debit_total=Decimal(50000), basis="total"),
  ),
  VoucherShape(
    name="payment from a provider balance kept outside 19xx, not a cash account",
    source_type="bank_transaction",
    lines=PROVIDER_BALANCE_PAYMENT,
    expected=VoucherDisplayAmount(amount=Decimal(250), debit_total=Decimal(250), basis="total"),
  ),
  VoucherShape(
    name="payment from a provider balance kept as a cash account",
    source_type="bank_transaction",
    lines=PROVIDER_BALANCE_PAYMENT,
    expected=VoucherDisplayAmount(amount=Decimal(200), debit_total=Decimal(250), basis="money"),
    extra_money_accounts=frozenset({"1686"}),
  ),
  VoucherShape(
    name="zero money line",
    source_type="correction",
    lines=(
      ("1930", 0, 0),
      ("2013", 300, 0),
      ("3305", 0, 300),
    ),
    expected=VoucherDisplayAmount(amount=Decimal(300), debit_total=Decimal(300), basis="total"),
  ),
  VoucherShape(
    name="öre amounts as numeric strings",
    source_type="bank_transaction",
    lines=(
      ("2645", "0.1", "0"),
      ("2614", "0", "0.1"),
      ("6540", "0.2", "0"),
      ("1930", "0", "0.2"),
    ),
    expected=VoucherDisplayAmount(amount=Decimal("0.2"), debit_total=Decimal("0.3"), basis="money"),
  ),
)
