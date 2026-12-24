"""Port of src/lib/vat/__tests__/voucher-rc-basis-twice-warning.test.ts: the VAT block's warning for typed lines that declare
one reverse-charge purchase twice. The rule itself, rc_basis_counted_twice, is pinned by reports; here: when the kontoplan is
read, and what the warning says. The kontoplan is a row in Postgres; reports' reading of it and its rule are stood in while
they are stubs."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import pytest
from api.reports import rc_basis_gaps, vat_revenue_accounts
from api.tests.parties.owner_fakes import fake_if_stubbed
from api.tests.vat.conftest import Filer
from api.vat.voucher_rc_basis_twice_warning import rc_basis_twice_voucher_warning, rc_basis_twice_warning
from sqlalchemy import text

pytestmark = pytest.mark.asyncio


def line(account: str, debit: int = 0, credit: int = 0) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit}


# An EU-services purchase of 1 000 kr on a cost account whose momskod reports ruta 21, with a 4535/4598 basis pair on top and
# its fiktiv moms once.
DOUBLED = [line("6541", 1000), line("1930", 0, 1000), line("4535", 1000), line("4598", 0, 1000), line("2645", 250), line("2614", 0, 250)]


async def _dynamic_vat_accounts(session: Any, company_id: Any) -> dict[str, Any]:
  """The accounts whose momskod is an EU-services purchase, as the declaration maps them."""
  rows = await session.execute(
    text("SELECT account_number FROM chart_of_accounts WHERE company_id = :c AND default_vat_treatment = 'reverse_charge_eu_services'"),
    {"c": company_id},
  )
  accounts = set(rows.scalars())
  return {"mappingByAccount": {a: {"box": "ruta21", "side": "debit"} for a in accounts}, "explicitAccounts": accounts}


def _counted_twice(lines: Sequence[Mapping[str, Any]], accounts: Mapping[str, Any]) -> dict[str, Any] | None:
  """The rule's answer for one 25 % purchase with a 4535 pair on top."""
  own = [row for row in lines if row["account_number"] in accounts["mappingByAccount"]]
  pair = [row for row in lines if row["account_number"] == "4535"]
  if not own:
    return None
  return {
    "own_ruta_accounts": [row["account_number"] for row in own],
    "basis_accounts": [row["account_number"] for row in pair],
    "reported_basis_amount": Decimal(sum(row["debit_amount"] for row in own + pair)),
    "expected_basis_amount": Decimal(sum(row["credit_amount"] for row in lines if row["account_number"] == "2614") * 4),
  }


@pytest.fixture
def chart_reads(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  """The kontoplan readings the warning asks for."""
  fake_if_stubbed(monkeypatch, vat_revenue_accounts, "fetch_dynamic_vat_accounts", _dynamic_vat_accounts)
  fake_if_stubbed(monkeypatch, rc_basis_gaps, "rc_basis_counted_twice", _counted_twice)
  reads = AsyncMock(side_effect=vat_revenue_accounts.fetch_dynamic_vat_accounts)
  monkeypatch.setattr(vat_revenue_accounts, "fetch_dynamic_vat_accounts", reads)
  return reads


async def with_6541(filer: Filer) -> None:
  await filer.session.execute(
    text("DELETE FROM chart_of_accounts WHERE company_id = :c AND account_number = '6541'"),
    {"c": filer.company_id},
  )
  await filer.session.execute(
    text(
      """INSERT INTO chart_of_accounts
           (user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance,
            default_vat_treatment, default_vat_rate)
         VALUES (:u, :c, '6541', 'IT-tjänster EU', 6, '65', 'expense', 'debit', 'reverse_charge_eu_services', 0.25)"""
    ),
    {"u": filer.user_id, "c": filer.company_id},
  )


async def warn(filer: Filer, lines: Sequence[Mapping[str, Any]], **fields: Any) -> Any:
  voucher: Any = {"entry_date": "2026-05-12", "lines": lines, **fields}
  return await rc_basis_twice_voucher_warning(filer.session, filer.company_id, voucher)


class TestRcBasisTwiceVoucherWarning:
  async def test_reads_nothing_for_lines_without_a_4598_line(self, filer: Filer, chart_reads: AsyncMock) -> None:
    lines = [line("6541", 1000), line("1930", 0, 1000), line("2645", 250), line("2614", 0, 250)]
    assert await warn(filer, lines) is None
    chart_reads.assert_not_awaited()

  async def test_asks_nothing_of_an_ingaende_balans(self, filer: Filer, chart_reads: AsyncMock) -> None:
    assert await warn(filer, DOUBLED, opening_balance=True) is None
    chart_reads.assert_not_awaited()

  async def test_warns_that_the_verifikat_counts_the_purchase_twice(self, filer: Filer, chart_reads: AsyncMock) -> None:
    await with_6541(filer)
    warning = await warn(filer, DOUBLED)
    assert warning == {
      "code": "REVERSE_CHARGE_BASIS_TWICE",
      "message_sv": "Verifikationen skulle räkna samma inköp två gånger i momsdeklarationen: konto 6541 redovisar själv underlaget i ruta 20-24, "
      + "och ett basbeloppspar mot 4598 redovisar det en gång till. Ruta 20-24 får 2\u00a0000,00 kr, men den fiktiva momsen är beräknad på "
      + "1\u00a0000,00 kr. Ta bort basbeloppsparet, eller bokför kostnaden på ett konto utan egen momsruta.",
      "message_en": "The voucher would count the purchase twice in the momsdeklaration: account 6541 reports ruta 20-24 itself, "
      + "and a basis pair against 4598 declares it again. Rutor 20-24 get 2\u00a0000,00 kr while the fiktiv moms is computed on 1\u00a0000,00 kr. "
      + "Remove the basis pair, or book the cost on an account without a ruta of its own.",
      "details": {"own_ruta_accounts": ["6541"], "basis_accounts": ["4535"], "reported_basis": 2000, "expected_basis": 1000},
    }
    chart_reads.assert_awaited_once_with(filer.session, filer.company_id)

  async def test_speaks_of_the_rattelse_when_the_lines_replace_a_posted_verifikat(self, filer: Filer, chart_reads: AsyncMock) -> None:
    await with_6541(filer)
    warning = await warn(filer, DOUBLED, replaces={"entry_date": "2026-05-12", "lines": [line("6541", 1000), line("1930", 0, 1000)]})
    assert warning["message_sv"].startswith("Rättelsen skulle räkna samma inköp två gånger i momsdeklarationen")
    assert warning["message_en"].startswith("The correction would count the purchase twice")

  async def test_leaves_the_pair_alone_beside_an_ordinary_cost_account(self, filer: Filer, chart_reads: AsyncMock) -> None:
    lines = [{**row, "account_number": "6540"} if row["account_number"] == "6541" else row for row in DOUBLED]
    assert await warn(filer, lines) is None
    chart_reads.assert_awaited_once()

  async def test_passes_a_failed_kontoplan_read_on(self, filer: Filer, chart_reads: AsyncMock) -> None:
    """The guard decides what it means."""
    chart_reads.side_effect = RuntimeError("chart unreadable")
    with pytest.raises(RuntimeError, match="chart unreadable"):
      await warn(filer, DOUBLED)


async def test_names_the_basis_accounts_when_the_cost_is_booked_on_one_itself() -> None:
  warning = rc_basis_twice_warning(
    {
      "own_ruta_accounts": [],
      "basis_accounts": ["4531", "4535"],
      "reported_basis_amount": Decimal(2000),
      "expected_basis_amount": Decimal(1000),
    },
    False,
  )
  assert "kontona 4531, 4535 redovisar själv" in warning["message_sv"]
  assert "accounts 4531, 4535 report ruta 20-24 itself" in warning["message_en"]
