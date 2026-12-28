"""BAS 138x is "Andra långfristiga fordringar" (src/lib/bokslut/ixbrl/__tests__/k2-andra-langfristiga-fordringar.test.ts): 1381
reversfordringar, 1385 kapitalförsäkring, 1389 its ackumulerade nedskrivningar.

The K2 mapping once put 1380-1389 under Andra långfristiga värdepappersinnehav, so every K2 årsredovisning and iXBRL document showed those
balances under the wrong post. K2's own text lists "värde av kapitalförsäkring" under Andra långfristiga fordringar (kapitel 11), and INK2R
2.12 (SRU 7235) takes 137x and 138x together."""

from typing import Any

import pytest
from api.accounts.bas_data import BAS_REFERENCE
from api.annual_report.ixbrl.k2_mapper import map_trial_balances_to_k2
from api.annual_report.trial_balance import TrialBalancePair
from api.tax.ink2.account_mappings import INK2R_ACCOUNT_MAPPINGS, is_account_in_mapping
from api.tests.annual_report.trial_balance_years import tb_row

FORDRINGAR, VARDEPAPPER = "AndraLangfristigaFordringar", "AndraLangfristigaVardepappersinnehav"


def _posts(*rows: dict[str, Any]) -> tuple[int, int]:
  """(fordringar, värdepappersinnehav) of a year holding only `rows`, balanced against 2099."""
  net = sum(row["closing_debit"] - row["closing_credit"] for row in rows)
  br = map_trial_balances_to_k2(TrialBalancePair([*rows, tb_row("2099", max(-net, 0), max(net, 0))], rows), None).br
  return int(br[FORDRINGAR].current), int(br[VARDEPAPPER].current)


class TestK21380To1389IsAndraLangfristigaFordringar:
  def test_pins_1381_1385_and_1389(self) -> None:
    assert _posts(tb_row("1381", 10_000, 0), tb_row("1385", 5_000, 0), tb_row("1389", 0, 2_000)) == (13_000, 0)

  @pytest.mark.parametrize("account", ["1380", "1381", "1382", "1383", "1384", "1385", "1387", "1388", "1389"])
  def test_the_account_is_not_a_vardepappersinnehav(self, account: str) -> None:
    assert _posts(tb_row(account, 1_000, 0)) == (1_000, 0)

  def test_keeps_135x_as_andra_langfristiga_vardepappersinnehav(self) -> None:
    assert _posts(tb_row("1350", 7_000, 0)) == (0, 7_000)

  def test_agrees_with_ink2r_for_every_bas_account_in_1350_to_1389(self) -> None:
    ink2r = {mapping.sru_code: mapping for mapping in INK2R_ACCOUNT_MAPPINGS}
    numbers = [account["account_number"] for account in BAS_REFERENCE]
    accounts = [number for number in numbers if "1350" <= number <= "1359" or "1370" <= number <= "1389"]
    assert len(accounts) > 10
    for account in accounts:
      is_fordran = is_account_in_mapping(account, ink2r["7235"])
      assert is_fordran or is_account_in_mapping(account, ink2r["7233"]), account
      assert _posts(tb_row(account, 1_000, 0)) == ((1_000, 0) if is_fordran else (0, 1_000)), account
