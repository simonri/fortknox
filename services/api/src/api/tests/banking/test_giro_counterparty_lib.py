"""Port of src/lib/transactions/__tests__/giro-counterparty.test.ts (22) and giro-register.test.ts (2).

The two cases of the page's words (giroSentence, giroShortLabel, the messages in both languages) run on the web
(apps/web/src/lib/transactions/giro-counterparty.test.ts, which holds all 22); the rest run here.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.tests.banking.ingest_world import failing_statement
from api.tests.tenancy.conftest import make_company
from api.transactions.giro_counterparty import (
  OwnGiro,
  SupplierCounterparty,
  SupplierGiro,
  build_giro_register,
  counterparty_giro_digits,
  giro_counterparty_for_wire,
  giro_key,
  may_read_giro,
  read_giro_counterparty,
)
from api.transactions.giro_register import load_giro_register
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# Valid check digits (Luhn), invented numbers: 123-4566, 999-0003 and 1234-5674 are bankgiro numbers, 12345-5 a plusgiro
# number.
OWN_BG = "123-4566"
SUPPLIER_BG = "999-0003"
SUPPLIER_BG8 = "1234-5674"
SUPPLIER_PG = "12345-5"

REGISTER = build_giro_register(
  {
    "own": [{"bankgiro": OWN_BG, "plusgiro": None}],
    "suppliers": [
      {"name": "Leverantör AB", "bankgiro": SUPPLIER_BG, "plusgiro": None},
      {"name": "Plusleverantör AB", "bankgiro": None, "plusgiro": SUPPLIER_PG},
      {"name": "Faktura Finans AB", "bankgiro": SUPPLIER_BG8, "plusgiro": None},
      {"name": "Annan Kund AB", "bankgiro": SUPPLIER_BG8, "plusgiro": None},
      # A card that wrongly carries the company's own bankgiro never names a row.
      {"name": "Felregistrerad AB", "bankgiro": "1234566", "plusgiro": None},
    ],
  }
)

OWN_DEPOSIT = OwnGiro("own_deposit", "bankgiro", OWN_BG, on_file=True)
OWN_PAYOUT = OwnGiro("own_payout", "bankgiro", OWN_BG, on_file=True)
SUPPLIER = SupplierCounterparty("bankgiro", SUPPLIER_BG, "Leverantör AB")


def row(amount: int = -100, **fields: str) -> dict[str, Any]:
  return {"amount": Decimal(amount), "description": "", "merchant_name": None, "counterparty_account": None, "reference": None, **fields}


class TestGiroKey:
  def test_drops_formatting_and_the_zero_padding_banks_add(self) -> None:
    assert giro_key("123-4566") == "1234566"
    assert giro_key("0000001234566") == "1234566"
    assert giro_key(None) == ""


class TestBankgirotThroughTheCompanyOwnGiro:
  @pytest.mark.parametrize(
    "description",
    [
      "BG 123-4566  00012",  # SEB deposit with serial
      "BG 1234566",  # unformatted
      "BGGIRERING 1234566",  # Danske Bank
      "BI  1234566 00012",  # Danske Bank
      "1234566: Bankgiro inbetalning",  # Swedbank statement file
      "1234566 BG-INSÄTTNING",  # Länsförsäkringar
    ],
  )
  def test_reads_a_deposit_to_the_own_bankgiro_on_file(self, description: str) -> None:
    assert read_giro_counterparty(row(500, description=description), REGISTER) == OWN_DEPOSIT

  def test_reads_the_swedbank_feed_which_sends_the_number_as_the_reference(self) -> None:
    assert read_giro_counterparty(row(500, description="Bankgiro inbetalning", reference="1234566"), REGISTER) == OWN_DEPOSIT

  def test_says_likely_not_on_file_when_the_company_has_no_bankgiro_registered(self) -> None:
    likely = OwnGiro("own_deposit", "bankgiro", "555-0009", on_file=False)
    assert read_giro_counterparty(row(500, description="BG 555-0009 00003"), REGISTER) == likely
    assert read_giro_counterparty(row(500, description="BG 555-0009"), None) == likely

  def test_reads_a_leverantorsbetalning_as_a_payout_even_when_a_supplier_card_carries_the_number(self) -> None:
    assert "1234566" not in REGISTER.suppliers
    assert read_giro_counterparty(row(-900, description="LBE 123-4566"), REGISTER) == OWN_PAYOUT
    assert read_giro_counterparty(row(-900, description="LBS9990-0003"), REGISTER) == OwnGiro("own_payout", "bankgiro", "9990-0003", on_file=False)

  def test_never_reads_a_phrase_against_the_sign_of_the_row(self) -> None:
    assert read_giro_counterparty(row(-500, description="1234566: Bankgiro inbetalning"), REGISTER) == OWN_PAYOUT
    assert read_giro_counterparty(row(500, description="LBE 555-0009"), REGISTER) is None

  def test_ignores_a_phrase_whose_number_fails_the_check_digit(self) -> None:
    assert read_giro_counterparty(row(500, description="BG 555-0001"), None) is None

  def test_reads_a_bare_number_as_the_own_giro_only_when_it_is_the_one_on_file(self) -> None:
    assert read_giro_counterparty(row(500, description="1234566 00017"), REGISTER) == OWN_DEPOSIT
    assert read_giro_counterparty(row(500, description="5550009 00017"), REGISTER) is None


class TestASupplierFromTheRegister:
  def test_names_the_supplier_behind_the_counterparty_bankgiro_of_an_outgoing_row(self) -> None:
    assert read_giro_counterparty(row(description="40012345678", counterparty_account=SUPPLIER_BG), REGISTER) == SUPPLIER

  def test_names_it_from_a_bg_or_pg_number_in_the_text_zero_padded_or_not(self) -> None:
    assert read_giro_counterparty(row(description="BG 0000009990003"), REGISTER) == SUPPLIER
    assert read_giro_counterparty(row(description="999-0003"), REGISTER) == SUPPLIER
    assert read_giro_counterparty(row(description="PG 12345-5"), REGISTER) == SupplierCounterparty("plusgiro", SUPPLIER_PG, "Plusleverantör AB")

  def test_names_nobody_when_several_suppliers_share_the_number(self) -> None:
    assert read_giro_counterparty(row(counterparty_account=SUPPLIER_BG8, description="4001234"), REGISTER) is None

  def test_never_names_a_supplier_on_a_deposit(self) -> None:
    assert read_giro_counterparty(row(500, counterparty_account=SUPPLIER_BG), REGISTER) is None

  def test_never_trusts_a_bare_number_for_a_supplier(self) -> None:
    assert read_giro_counterparty(row(description="9990003"), REGISTER) is None

  def test_adds_nothing_when_the_bank_already_named_the_counterparty(self) -> None:
    assert read_giro_counterparty(row(description="SOLAR SVERIGE AB BG 999-0003"), REGISTER) is None
    named = row(description="40012345678", merchant_name="Leverantör AB", counterparty_account=SUPPLIER_BG)
    assert read_giro_counterparty(named, REGISTER) is None
    assert read_giro_counterparty(row(500, description="Kund AB BG 123-4566"), REGISTER) is None

  def test_reads_the_bank_text_not_a_title_the_person_edited(self) -> None:
    edited = row(500, description="Kundbetalning", original_description="BG 123-4566 00012")
    assert read_giro_counterparty(edited, REGISTER) == OWN_DEPOSIT

  def test_names_nobody_without_a_register_and_for_an_unknown_giro(self) -> None:
    assert read_giro_counterparty(row(counterparty_account=SUPPLIER_BG), None) is None
    assert read_giro_counterparty(row(counterparty_account="555-0009"), REGISTER) is None


class TestCounterpartyGiroDigits:
  def test_returns_the_counterparty_giro_numbers_of_the_row_named_or_not(self) -> None:
    assert counterparty_giro_digits(row(counterparty_account=SUPPLIER_BG, description="40012345678")) == ["9990003"]
    assert counterparty_giro_digits(row(description="SOLAR SVERIGE AB BG 999-0003")) == ["9990003"]
    assert counterparty_giro_digits(row(description="TIC BG 0000009990003 Bg-bet. via internet")) == ["9990003"]

  def test_returns_nothing_for_settlement_through_the_own_giro_or_a_bare_number(self) -> None:
    assert counterparty_giro_digits(row(description="LBE 999-0003")) == []
    assert counterparty_giro_digits(row(description="9990003")) == []


class TestMayReadGiro:
  def test_is_true_only_for_rows_a_register_could_add_something_to(self) -> None:
    assert may_read_giro(row(500, description="BG 123-4566 00012")) is True
    assert may_read_giro(row(counterparty_account=SUPPLIER_BG)) is True
    assert may_read_giro(row(description="Spotify AB")) is False
    assert may_read_giro(row(description="Kortköp 123456")) is False


class TestOnTheWire:
  def test_carries_on_file_or_name(self) -> None:
    likely = OwnGiro("own_deposit", "bankgiro", "555-0009", on_file=False)
    assert giro_counterparty_for_wire(likely) == {"kind": "own_deposit", "scheme": "bankgiro", "giro": "555-0009", "on_file": False}
    assert giro_counterparty_for_wire(SUPPLIER) == {"kind": "supplier", "scheme": "bankgiro", "giro": SUPPLIER_BG, "name": "Leverantör AB"}


async def _on_file(session: AsyncSession, company: UUID, user: User, *, bankgiro: str, plusgiro: str, supplier: str) -> None:
  await session.execute(
    text("""INSERT INTO company_settings (company_id, user_id, bankgiro) VALUES (:c, :u, :bg)
            ON CONFLICT (company_id) DO UPDATE SET bankgiro = EXCLUDED.bankgiro"""),
    {"c": company, "u": user.id, "bg": bankgiro},
  )
  await session.execute(
    text("INSERT INTO cash_accounts (company_id, ledger_account, name, currency, plusgiro) VALUES (:c, '1920', 'PlusGiro', 'SEK', :pg)"),
    {"c": company, "pg": plusgiro},
  )
  await session.execute(
    text("""INSERT INTO suppliers (company_id, user_id, name, supplier_type, bankgiro)
            VALUES (:c, :u, 'Leverantör AB', 'swedish_business', :bg), (:c, :u, 'Utan giro AB', 'swedish_business', NULL)"""),
    {"c": company, "u": user.id, "bg": supplier},
  )


@pytest.mark.asyncio
class TestLoadGiroRegister:
  async def test_reads_the_own_giro_from_settings_and_cash_accounts_and_the_supplier_cards_with_a_giro(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    other = await make_company(session, user.id, name="Annat AB", active=False)
    await _on_file(session, company, user, bankgiro="123-4566", plusgiro="12345-5", supplier="999-0003")
    await _on_file(session, other, user, bankgiro="555-0009", plusgiro="4567-4", supplier="1234-5674")

    register = await load_giro_register(session, company)

    assert list(register.own.items()) == [("1234566", "bankgiro"), ("123455", "plusgiro")]
    assert register.suppliers == {"9990003": SupplierGiro("bankgiro", ("Leverantör AB",))}

  async def test_leaves_a_part_empty_when_its_read_fails(self, session: AsyncSession, company: UUID, user: User) -> None:
    await _on_file(session, company, user, bankgiro="123-4566", plusgiro="12345-5", supplier="999-0003")

    async with failing_statement(session, "company_settings"), failing_statement(session, "cash_accounts"), failing_statement(session, "suppliers"):
      register = await load_giro_register(session, company)

    assert register.own == {}
    assert register.suppliers == {}
