"""The finansiella poster of the K2 resultaträkning (src/lib/bokslut/ixbrl/__tests__/k2-mapper-financial-rows.test.ts).

INK2R 3.12-3.18 and these posts are the same ÅRL rows (crm#1726): an account must land on the same row in both."""

import pytest
from api.accounts.bas_data.class_8_financial import CLASS_8_ACCOUNTS
from api.annual_report.ixbrl.k2_mapper import K2_RR_MAPPINGS, map_trial_balances_to_k2
from api.annual_report.trial_balance import TrialBalancePair
from api.reports.sign_reclassification import is_in_ranges
from api.tax.ink2.account_mappings import INK2R_ACCOUNT_MAPPINGS, is_account_in_mapping
from api.tests.annual_report.ixbrl_inputs import amount
from api.tests.annual_report.trial_balance_years import tb_row

KONCERN = "ResultatAndelarKoncernforetag"
INTRESSE = "ResultatAndelarIntresseforetagGemensamtStyrda"
AGARINTRESSE = "ResultatOvrigaforetagAgarintresse"
OVRIGA_FINANSIELLA = "ResultatOvrigaFinansiellaAnlaggningstillgangar"
RANTEINTAKTER = "OvrigaRanteintakterLiknandeResultatposter"
NEDSKRIVNINGAR = "NedskrivningarFinansiellaAnlaggningstillgangarKortfristigaPlaceringar"
RANTEKOSTNADER = "RantekostnaderLiknandeResultatposter"

SRU_TO_CONCEPT = {
  "7414": KONCERN,
  "7415": INTRESSE,
  "7423": AGARINTRESSE,
  "7416": OVRIGA_FINANSIELLA,
  "7417": RANTEINTAKTER,
  "7521": NEDSKRIVNINGAR,
  "7522": RANTEKOSTNADER,
}


def _k2_concepts(account: str) -> list[str]:
  return [mapping.concept for mapping in K2_RR_MAPPINGS if is_in_ranges(account, mapping.ranges)]


def _ink2r_concepts(account: str) -> list[str | None]:
  income = (mapping for mapping in INK2R_ACCOUNT_MAPPINGS if mapping.section == "income_statement")
  return [SRU_TO_CONCEPT.get(mapping.sru_code) for mapping in income if is_account_in_mapping(account, mapping)]


def _closed_year(account: str, debit: int, credit: int) -> TrialBalancePair:
  """A closed year: the result account is open before the closing, 2099 carries the result after it."""
  result = credit - debit
  bank = tb_row("1930", max(result, 0), max(-result, 0))
  return TrialBalancePair([bank, tb_row("2099", max(-result, 0), max(result, 0))], [bank, tb_row(account, debit, credit)])


class TestTheMapping:
  def test_every_account_8000_to_8499_is_on_the_row_of_its_ink2r_field(self) -> None:
    accounts = [str(number) for number in range(8000, 8500)]
    k2 = {account: _k2_concepts(account) for account in accounts}
    assert k2 == {account: _ink2r_concepts(account) for account in accounts}
    assert [account for account in accounts if len(k2[account]) != 1] == []

  def test_every_bas_class_8_account_up_to_8499_is_on_the_row_of_its_bas_sru_code(self) -> None:
    accounts = [account for account in CLASS_8_ACCOUNTS if account["account_number"] <= "8499"]
    assert len(accounts) > 100
    assert {account["account_number"]: _k2_concepts(account["account_number"]) for account in accounts} == {
      account["account_number"]: [SRU_TO_CONCEPT[account["sru_code"] or ""]] for account in accounts
    }

  @pytest.mark.parametrize(
    ("account", "concept"),
    [
      ("8069", KONCERN),
      ("8070", NEDSKRIVNINGAR),
      ("8089", NEDSKRIVNINGAR),
      ("8090", KONCERN),
      ("8112", INTRESSE),
      ("8113", AGARINTRESSE),
      ("8114", INTRESSE),
      ("8118", AGARINTRESSE),
      ("8123", AGARINTRESSE),
      ("8133", AGARINTRESSE),
      ("8169", INTRESSE),
      ("8170", NEDSKRIVNINGAR),
      ("8189", NEDSKRIVNINGAR),
      ("8190", INTRESSE),
      ("8200", OVRIGA_FINANSIELLA),
      ("8210", OVRIGA_FINANSIELLA),
      ("8269", OVRIGA_FINANSIELLA),
      ("8270", NEDSKRIVNINGAR),
      ("8289", NEDSKRIVNINGAR),
      ("8290", OVRIGA_FINANSIELLA),
      ("8299", OVRIGA_FINANSIELLA),
      ("8300", RANTEINTAKTER),
      ("8369", RANTEINTAKTER),
      ("8370", NEDSKRIVNINGAR),
      ("8389", NEDSKRIVNINGAR),
      ("8390", RANTEINTAKTER),
      ("8400", RANTEKOSTNADER),
      ("8499", RANTEKOSTNADER),
    ],
  )
  def test_boundary_account(self, account: str, concept: str) -> None:
    assert _k2_concepts(account) == [concept]


class TestTheStatement:
  def test_a_dividend_on_8210_is_ovriga_finansiella_anlaggningstillgangar_not_agarintresse(self) -> None:
    mapping = map_trial_balances_to_k2(_closed_year("8210", 0, 50_000), _closed_year("8210", 0, 20_000))
    assert mapping.rr[OVRIGA_FINANSIELLA] == amount(50_000, 20_000)
    assert mapping.rr[AGARINTRESSE] == amount(0, 0)
    assert mapping.totals.finansiella_poster.current == 50_000
    assert mapping.totals.arets_resultat.current == 50_000
    assert mapping.unmapped_accounts == []

  def test_a_write_down_of_other_shares_on_8271_is_a_nedskrivning_and_keeps_the_result(self) -> None:
    mapping = map_trial_balances_to_k2(_closed_year("8271", 30_000, 0), None)
    assert mapping.rr[NEDSKRIVNINGAR] == amount(30_000)
    assert mapping.rr[OVRIGA_FINANSIELLA].current == 0
    assert mapping.totals.finansiella_poster.current == -30_000
    assert mapping.totals.arets_resultat.current == -30_000

  def test_a_dividend_on_8113_is_agarintresse(self) -> None:
    mapping = map_trial_balances_to_k2(_closed_year("8113", 0, 12_000), None)
    assert mapping.rr[AGARINTRESSE] == amount(12_000)
    assert mapping.rr[INTRESSE].current == 0
