"""Port of src/lib/bookkeeping/__tests__/sru-mapping.test.ts.

sru_code is what the chart of accounts shows, what new accounts are seeded with and what the SIE export writes as #SRU.
It must be the INK2R post the INK2 engine files the account under (support report 2026-09-10: 2614 and 2645 showed 7231
"Andelar i intresseföretag" instead of 7369 "Övriga skulder").

needs_stub: compute_sru_code reads reports' INK2R_ACCOUNT_MAPPINGS (api.reports.service.ink2r_account_mappings), a
PortStub until reports ports lib/reports/ink2/account-mappings.ts (PLAN 4.10).
"""

import pytest
from api.accounts.bas_reference import BAS_REFERENCE
from api.accounts.sru_mapping import compute_sru_code
from api.reports import service as reports

pytestmark = pytest.mark.needs_stub("api.reports.service.ink2r_account_mappings")


class TestComputeSruCode:
  @pytest.mark.parametrize(
    ("account", "expected"),
    [
      ("2614", "7369"),  # utgående moms omvänd betalskyldighet: övriga skulder
      ("2645", "7369"),  # beräknad ingående moms på förvärv från utlandet
      ("2611", "7369"),
      ("2731", "7369"),
      ("2510", "7368"),  # skatteskulder
      ("2990", "7370"),  # upplupna kostnader
      ("2440", "7365"),  # leverantörsskulder
      ("2081", "7301"),  # bundet eget kapital
      ("2099", "7302"),  # fritt eget kapital
      ("1249", "7215"),  # maskiner och inventarier, not 7202 (förskott immateriella)
      ("1510", "7251"),
      ("1930", "7281"),
      ("1310", "7230"),  # group account, same post as 1311-1316
      ("1318", "7230"),
      ("1420", "7241"),  # tillsatsmaterial, same post as råvaror
      ("3001", "7410"),
      ("5010", "7513"),
      ("7010", "7514"),
      ("8310", "7417"),
      ("8999", "7450"),
      # Official BAS kopplingstabell (bas.se INK2_P1_intervall-241119), not the decade-shifted table the engine carried
      # until 2026-09-11.
      ("2410", "7361"),  # andra kortfristiga låneskulder till kreditinstitut
      ("2480", "7360"),  # checkräkningskredit
      ("2420", "7362"),
      ("2460", "7367"),
      ("1580", "7251"),  # kontokortsfordringar are kundfordringar
      ("1520", "7251"),
      ("2130", "7321"),  # periodiseringsfond nr 2
      ("1380", "7235"),
      ("1280", "7217"),
      ("8200", "7416"),
      ("8270", "7521"),
      ("4960", "7512"),
      ("8810", "7420"),
      ("8990", "7450"),
    ],
  )
  def test_maps_to_ink2r(self, account: str, expected: str) -> None:
    assert compute_sru_code(account) == expected

  def test_returns_none_for_numbers_no_ink2r_post_covers(self) -> None:
    assert compute_sru_code("1395") is None
    assert compute_sru_code("2105") is None
    assert compute_sru_code("8500") is None
    assert compute_sru_code("") is None
    assert compute_sru_code("19300") is None

  def test_never_returns_a_code_outside_the_ink2r_field_list(self) -> None:
    known = {m["sruCode"] for m in reports.ink2r_account_mappings()} | {"7450"}
    for account in BAS_REFERENCE:
      code = compute_sru_code(account["account_number"])
      if code is not None:
        assert code in known, f"{account['account_number']} -> {code}"

  def test_agrees_with_the_sru_code_stored_in_the_bas_reference_data_for_every_account(self) -> None:
    drift = [
      f"{a['account_number']}: data {a['sru_code']} vs computed {compute_sru_code(a['account_number'])}"
      for a in BAS_REFERENCE
      if a["sru_code"] != compute_sru_code(a["account_number"])
    ]
    assert drift == []
