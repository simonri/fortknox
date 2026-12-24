"""Port of src/lib/payments/__tests__/paying-account.test.ts (14 its): resolvePayingAccount, the one rule for which company
account a payment file pays from (crm#1483, api.transactions.payments.paying_account).

The TS answered cash_accounts per read; here the accounts and their bank connections are real rows, so the assertions on the
query chain (kind = 'bank', the primary never asked) read the answer they protect instead. A failed account read is the
connections table being unreadable (renamed inside the test's transaction)."""

from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.bookkeeping.service import BookkeepingDatabaseError
from api.models.user import User
from api.tests.banking.conftest import insert_bank_connection, insert_cash_account
from api.transactions.payments.paying_account import derived_bic_warning_sv, paying_account_missing_sv, resolve_paying_account
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

log = structlog.get_logger()

# The account the books say 1930 is, connected to SEB: the bank reports its IBAN.
IBAN_1930 = "SE4550000000058398257466"
# The savings account, the IBAN SEK invoices print (and the settings mirror carries).
IBAN_1931 = "SE7150000000058391234567"
FOREIGN_IBAN = "DK5000400440116243"


class World:
  def __init__(self, session: AsyncSession, company_id: UUID, user_id: UUID) -> None:
    self.session, self.company_id, self.user_id = session, company_id, user_id

  async def account(self, **columns: Any) -> str:
    """makePayingCashAccount: the primary SEK bank account Företagskonto on 1930."""
    return str(await insert_cash_account(self.session, self.company_id, **{"name": "Företagskonto", "is_primary": True, **columns}))

  async def savings(self, **columns: Any) -> str:
    return await self.account(**{"name": "Sparkonto", "ledger_account": "1931", "is_primary": False, **columns})

  async def connection(self, bank_name: str, bic: str | None) -> UUID:
    connection_id = await insert_bank_connection(self.session, self.company_id, self.user_id, bank_name=bank_name)
    await self.session.execute(text("UPDATE bank_connections SET bic = :b WHERE id = :id"), {"b": bic, "id": connection_id})
    return connection_id

  async def resolve(self, settings: dict[str, Any] | None = None, booked_ledger_account: str | None = None) -> dict[str, Any]:
    return await resolve_paying_account(self.session, self.company_id, log, settings=settings, booked_ledger_account=booked_ledger_account)

  async def only(self, settings: dict[str, Any] | None = None, **columns: Any) -> dict[str, Any]:
    """The answer for a company whose one account has these columns."""
    await self.session.execute(text("DELETE FROM cash_accounts WHERE company_id = :c"), {"c": self.company_id})
    await self.account(**columns)
    resolution = await self.resolve(settings)
    assert resolution["ok"], resolution
    return resolution["account"]


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user.id)


class TestResolvePayingAccount:
  async def test_pays_from_the_primary_not_the_iban_invoices_print(self, world: World) -> None:
    """crm#1483, the customer's shape: 1930 (primary) and 1931 (savings) both connected at SEB; the SEK invoice default prints
    1931, so settings carry 1931."""
    seb = await world.connection("SEB", "ESSESESS")
    primary = await world.account(bank_connection_id=seb, iban=IBAN_1930)
    await world.savings(bank_connection_id=seb, iban=IBAN_1931, payee_iban=IBAN_1931)

    assert await world.resolve({"iban": IBAN_1931, "bic": "ESSESESS"}) == {
      "ok": True,
      "account": {
        "cash_account_id": primary,
        "name": "Företagskonto",
        "ledger_account": "1930",
        "iban_last4": "7466",
        "iban": IBAN_1930,
        "bic": "ESSESESS",
        "bic_derived": False,
      },
    }

  async def test_pays_a_booked_run_from_the_account_its_verifikat_credits(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.account(payee_iban=IBAN_1930)
    payroll = await world.savings(name="Lönekonto", payee_iban=IBAN_1931)

    async def never(*_: Any) -> str:
      raise AssertionError("the verifikat decides: the primary is never asked")

    monkeypatch.setattr("api.transactions.payments.paying_account.resolve_primary_bank_account", never)
    account = (await world.resolve(None, "1931"))["account"]
    assert (account["cash_account_id"], account["ledger_account"], account["iban"]) == (payroll, "1931", IBAN_1931)

  async def test_takes_the_banks_iban_on_a_connected_account_and_the_entered_one_on_a_manual(self, world: World) -> None:
    connection = await world.connection("SEB", None)
    assert (await world.only(bank_connection_id=connection, iban=IBAN_1930, payee_iban=IBAN_1931))["iban"] == IBAN_1930
    assert (await world.only(iban=IBAN_1930, payee_iban=IBAN_1931))["iban"] == IBAN_1931
    # Each falls back to the other.
    assert (await world.only(bank_connection_id=connection, payee_iban=IBAN_1931))["iban"] == IBAN_1931
    assert (await world.only(iban=" se45 5000 0000 0583 9825 7466 "))["iban"] == IBAN_1930

  async def test_borrows_the_settings_iban_and_bic_for_the_only_sek_bank_account(self, world: World) -> None:
    primary = await world.account()
    assert await world.resolve({"iban": IBAN_1931, "bic": "ESSESESS"}) == {
      "ok": True,
      "account": {
        "cash_account_id": primary,
        "name": "Företagskonto",
        "ledger_account": "1930",
        "iban_last4": "4567",
        "iban": IBAN_1931,
        # The BIC saved beside that IBAN, as before: no lookup, no warning.
        "bic": "ESSESESS",
        "bic_derived": False,
      },
    }

  async def test_still_borrows_the_settings_iban_once_the_company_adds_a_card(self, world: World) -> None:
    primary = await world.account()
    await world.account(name="Företagskort", ledger_account="2890", is_primary=False, kind="card")
    account = (await world.resolve({"iban": IBAN_1931, "bic": "ESSESESS"}))["account"]
    assert (account["cash_account_id"], account["ledger_account"], account["iban"]) == (primary, "1930", IBAN_1931)

  async def test_borrows_the_settings_iban_for_a_company_with_no_cash_accounts_on_the_historical_1930(self, world: World) -> None:
    await world.session.execute(text("DELETE FROM cash_accounts WHERE company_id = :c"), {"c": world.company_id})
    assert await world.resolve({"iban": IBAN_1930, "bic": None}) == {
      "ok": True,
      "account": {
        "cash_account_id": None,
        "name": None,
        "ledger_account": "1930",
        "iban_last4": "7466",
        "iban": IBAN_1930,
        "bic": "ESSESESS",
        "bic_derived": True,
      },
    }

  async def test_refuses_rather_than_borrow_with_several_sek_bank_accounts_naming_the_account(self, world: World) -> None:
    primary = await world.account()
    await world.savings(payee_iban=IBAN_1931)
    resolution = await world.resolve({"iban": IBAN_1931, "bic": "ESSESESS"})
    assert resolution == {
      "ok": False,
      "missing": "iban",
      "account": {"cash_account_id": primary, "name": "Företagskonto", "ledger_account": "1930", "iban_last4": None},
    }
    assert paying_account_missing_sv("iban", resolution["account"]) == (
      "Betalfilen betalar från Företagskonto (1930), men kontot saknar IBAN. "
      + "Fyll i kontots IBAN under Inställningar → Fakturor, Bankkonton för kundfakturor."
    )

  async def test_refuses_a_booked_verifikat_account_without_a_cash_account_row(self, world: World) -> None:
    await world.savings(is_primary=True, payee_iban=IBAN_1931)
    resolution = await world.resolve({"iban": IBAN_1930}, "1930")
    assert resolution == {
      "ok": False,
      "missing": "iban",
      "account": {"cash_account_id": None, "name": None, "ledger_account": "1930", "iban_last4": None},
    }
    assert paying_account_missing_sv("iban", resolution["account"]) == (
      "Betalfilen betalar från konto 1930, men inget bankkonto med IBAN hör till det. "
      + "Lägg till bankkontot och dess IBAN under Inställningar → Fakturor, Bankkonton för kundfakturor."
    )

  async def test_falls_back_to_the_only_enabled_sek_account_when_the_primary_cannot_carry_a_payment(self, world: World) -> None:
    await world.account(enabled=False, payee_iban=IBAN_1930)
    payroll = await world.savings(name="Lönekonto", payee_iban=IBAN_1931)
    account = (await world.resolve())["account"]
    assert (account["cash_account_id"], account["ledger_account"], account["iban"]) == (payroll, "1931", IBAN_1931)

  async def test_throws_on_a_failed_account_read_instead_of_guessing_an_account(self, world: World) -> None:
    await world.account()
    await world.session.execute(text("ALTER TABLE bank_connections RENAME TO bank_connections_hidden"))
    with pytest.raises(BookkeepingDatabaseError) as failed:
      await world.resolve()
    assert failed.value.operation == "resolve_paying_account"

  async def test_reads_no_other_companys_accounts(self, world: World) -> None:
    """Not in the TS file: another company's 1930 never answers for this one."""
    await world.account(payee_iban=IBAN_1930)
    resolution = await resolve_paying_account(world.session, uuid4(), log, settings=None)
    assert resolution["ok"] is False
    assert resolution["account"]["cash_account_id"] is None


class TestBic:
  async def test_takes_the_bic_saved_on_the_account_first_then_the_connections(self, world: World) -> None:
    nordea = await world.connection("Nordea", "NDEASESS")
    saved = await world.only(bank_connection_id=nordea, payee_iban=IBAN_1930, bic="handsess")
    assert (saved["bic"], saved["bic_derived"]) == ("HANDSESS", False)
    lunar = await world.connection("Lunar", "LUNADK2B")
    named = await world.only(bank_connection_id=lunar, iban=IBAN_1930)
    assert (named["bic"], named["bic_derived"]) == ("LUNADK2B", False)

  async def test_derives_the_bic_from_the_iban_then_the_clearing_number_then_the_bank_name(self, world: World) -> None:
    from_iban = await world.only(payee_iban=IBAN_1930, clearing_number="6000")
    assert (from_iban["bic"], from_iban["bic_derived"]) == ("ESSESESS", True)
    from_clearing = await world.only(payee_iban=FOREIGN_IBAN, clearing_number="6000")
    assert (from_clearing["bic"], from_clearing["bic_derived"]) == ("HANDSESS", True)
    from_name = await world.only(payee_iban=FOREIGN_IBAN, bank_name="Länsförsäkringar Bank")
    assert (from_name["bic"], from_name["bic_derived"]) == ("ELLFSESS", True)
    assert derived_bic_warning_sv(from_name) == (
      "BIC (ELLFSESS) för Företagskonto (1930) härleddes från kontots IBAN, clearingnummer eller banknamn. "
      + "Spara BIC under Inställningar → Fakturor, Bankkonton för kundfakturor om banken avvisar filen."
    )

  async def test_never_pairs_the_settings_bic_with_an_accounts_own_iban(self, world: World) -> None:
    account = await world.only({"iban": IBAN_1931, "bic": "NDEASESS"}, payee_iban=IBAN_1930)
    assert (account["iban"], account["bic"], account["bic_derived"]) == (IBAN_1930, "ESSESESS", True)

  async def test_refuses_a_bank_it_cannot_name_naming_the_account(self, world: World) -> None:
    primary = await world.account(payee_iban=FOREIGN_IBAN)
    assert await world.resolve() == {
      "ok": False,
      "missing": "bic",
      "account": {"cash_account_id": primary, "name": "Företagskonto", "ledger_account": "1930", "iban_last4": "6243"},
    }
