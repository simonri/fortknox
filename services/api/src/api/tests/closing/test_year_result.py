"""The result the bolagsskatt and the periodiseringsfond's 25 % cap rest on, and the income-tax accounts it leaves out
(src/lib/bokslut/__tests__/result-before-tax.test.ts and income-tax-accounts.test.ts). The agreement with INK2 on a real ledger is
Accounted's tool suite; here, the rule itself."""

from decimal import Decimal
from uuid import UUID

import pytest
from api.closing.bolagsskatt import is_income_tax_account, read_year_result
from api.reports import service as reports
from api.tax.ink2.account_mappings import INK2R_ACCOUNT_MAPPINGS, is_account_in_mapping

COMPANY = UUID(int=1)


class TestIncomeTaxAccounts:
  def test_agrees_with_the_ink2_mapping_for_skatt_pa_arets_resultat_on_every_88xx_89xx_account(self) -> None:
    mapping = next(mapping for mapping in INK2R_ACCOUNT_MAPPINGS if mapping.sru_code == "7528")
    accounts = [str(number) for number in range(8800, 9000)]
    assert [account for account in accounts if is_income_tax_account(account) != is_account_in_mapping(account, mapping)] == []

  def test_covers_the_tax_accounts_not_arets_resultat_or_bokslutsdispositioner(self) -> None:
    assert all(is_income_tax_account(account) for account in ("8910", "8920", "8930", "8940", "8980"))
    assert not any(is_income_tax_account(account) for account in ("8990", "8999", "8811", "8819", "8850"))


@pytest.mark.asyncio
class TestReadYearResult:
  @pytest.fixture(autouse=True)
  def ledger(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.closing_entry_modes: list[str] = []

    async def trial_balance(_: object, company_id: UUID, fiscal_period_id: str, *, closing_entry: str) -> dict[str, object]:
      assert (company_id, fiscal_period_id) == (COMPANY, "period-1")
      self.closing_entry_modes.append(closing_entry)
      zero = Decimal(0)
      return {
        "rows": [
          {"account_number": account, "closing_debit": max(balance, zero), "closing_credit": max(-balance, zero)} for account, balance in self.balances.items()
        ]
      }

    monkeypatch.setattr(reports, "generate_trial_balance", trial_balance)

  async def read(self, balances: dict[str, int | str]) -> tuple[Decimal, Decimal]:
    """(before dispositions, before tax) of a ledger of closing balances, debit positive."""
    self.balances = {account: Decimal(balance) for account, balance in balances.items()}
    result = await read_year_result(None, COMPANY, "period-1")  # type: ignore[arg-type]
    return result["beforeDispositions"], result["beforeTax"]

  async def test_reads_the_trial_balance_without_the_resultatavslut_the_view_the_declaration_reads(self) -> None:
    await self.read({})
    assert self.closing_entry_modes == ["exclude-final"]

  async def test_counts_every_result_account_whichever_voucher_booked_it(self) -> None:
    # Pågående arbeten (3010), a stock count (4960) and depreciation (7832) are year_end vouchers; 6991 a correction's own account.
    balances: dict[str, int | str] = {"3001": -300_000, "3010": -25_000, "4960": 40_000, "5010": 200_000}
    balances |= {"6991": 7_000, "7533": 5_000, "7832": 10_000, "8410": 1_000}
    assert await self.read(balances) == (62_000, 62_000)

  async def test_leaves_out_the_balance_sheet_the_income_tax_and_arets_resultat(self) -> None:
    balances: dict[str, int | str] = {"1930": 999_999, "2099": -999_999, "3001": -100_000, "8910": 20_000, "8920": 1_000, "8930": -500}
    # 8990: an omföring by hand.
    balances |= {"8940": 3_000, "8980": 100, "8990": 80_000, "8999": 80_000}
    assert await self.read(balances) == (100_000, 100_000)

  async def test_keeps_the_dispositions_apart_in_resultat_fore_skatt_not_before_them(self) -> None:
    assert await self.read({"3001": -100_000, "8811": 25_000, "8819": -10_000, "8853": 5_000}) == (100_000, 80_000)

  async def test_reads_a_loss_as_negative_and_adds_in_ore(self) -> None:
    assert await self.read({"3001": "-0.1", "3010": "-0.2", "5010": "1000.15"}) == (Decimal("-999.85"), Decimal("-999.85"))

  async def test_reads_an_empty_year_as_zero(self) -> None:
    assert await self.read({}) == (0, 0)
