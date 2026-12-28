"""The momsdeklaration's local checks (src/lib/reports/__tests__/vat-declaration-checks.test.ts). Their full texts are pinned
against Node in tests/parity/reports/test_parity_vat_checks.py."""

from collections.abc import Mapping
from typing import Any

import pytest
from api.reports.vat_declaration import RUTOR
from api.reports.vat_declaration_checks import VatDeclarationCheck, VatDeclarationCheckContext, run_vat_declaration_checks
from api.reports.vat_filing_gate import is_filing_blocked


def check(totals: Mapping[str, Any] | None = None, context: VatDeclarationCheckContext | None = None, /, **amounts: float) -> list[VatDeclarationCheck]:
  """The findings on a declaration of these rutor ("r05=100000"), every other one zero."""
  return run_vat_declaration_checks({**dict.fromkeys(RUTOR, 0), **{f"ruta{name[1:]}": amount for name, amount in amounts.items()}}, totals, context)


def codes(findings: list[VatDeclarationCheck]) -> list[str]:
  return [finding["code"] for finding in findings]


def text(finding: VatDeclarationCheck, key: str = "message") -> str:
  """The message with the no-break spaces of its amounts as plain ones, and its minus signs as hyphens."""
  return " ".join(str(finding.get(key, "")).split()).replace("\N{MINUS SIGN}", "-")


def found(findings: list[VatDeclarationCheck], code: str) -> VatDeclarationCheck:
  return next(finding for finding in findings if finding["code"] == code)


def debits(**accounts: float) -> dict[str, dict[str, float]]:
  return {name[1:]: {"debit": amount, "credit": 0} for name, amount in accounts.items()}


class TestConsistentDeclarations:
  def test_a_balanced_sales_only_declaration(self) -> None:
    assert check(r05=100000, r10=25000, r49=25000) == []

  def test_a_balanced_declaration_with_reverse_charge_basis_and_output(self) -> None:
    assert check(r21=10000, r30=2500, r48=2500) == []


class TestReverseChargePair:
  def test_output_without_basis_is_an_error(self) -> None:
    finding = found(check(r05=78852, r10=19713, r30=2500, r48=2500, r49=19713), "RC_BASIS_MISSING")
    assert finding["status"] == "ERROR"
    assert "ruta 30-32" in finding["message"]
    assert "ruta 20-24" in finding["message"]

  def test_a_basis_only_partially_reported_is_an_error(self) -> None:
    """One corrected voucher out of ~39 cleared the check while ~51 tkr of basis was still missing (2026-07-24)."""
    finding = found(check(r21=2109.16, r30=13446.18, r48=13446.18), "RC_BASIS_MISSING")
    assert finding["status"] == "ERROR"
    assert "saknas" in finding["message"]

  def test_a_basis_inside_the_per_voucher_rounding_tolerance_is_silent(self) -> None:
    assert not {"RC_BASIS_MISSING", "RC_OUTPUT_MISSING"} & {*codes(check(r21=9990, r30=2500, r48=2500))}

  def test_a_whole_voucher_of_basis_missing_beyond_the_tolerance(self) -> None:
    assert found(check(r21=9000, r30=2500, r48=2500), "RC_BASIS_MISSING")["status"] == "ERROR"

  def test_a_basis_above_what_the_output_accounts_for(self) -> None:
    assert found(check(r21=60000, r30=2500, r48=2500), "RC_OUTPUT_MISSING")["status"] == "ERROR"

  def test_a_basis_without_any_output(self) -> None:
    assert found(check(r21=10000, r48=2500, r49=-2500), "RC_OUTPUT_MISSING")["status"] == "ERROR"

  def test_warns_when_input_vat_is_materially_smaller_than_the_output(self) -> None:
    assert found(check(r21=10000, r30=2500, r48=100, r49=2400), "RC_INPUT_VAT_MISMATCH")["status"] == "WARNING"


class TestReverseChargeInputAccounts:
  """RC_INPUT_VAT_MISMATCH against 2645 and 2647: ruta 48 also holds ordinary input VAT, which hid a missing half."""

  def test_warns_when_nothing_is_on_2645_or_2647_though_ruta_48_is_larger(self) -> None:
    rutor = {"r21": 200000, "r30": 50000, "r48": 60000, "r49": -10000}
    assert "RC_INPUT_VAT_MISMATCH" not in codes(check(**rutor))
    finding = found(check(debits(a2641=60000), **rutor), "RC_INPUT_VAT_MISMATCH")
    assert finding["status"] == "WARNING"
    assert "50 000 kr" in text(finding)
    assert "saknas" in text(finding)

  def test_is_silent_when_2645_mirrors_the_output(self) -> None:
    findings = check(debits(a2641=60000, a2645=50000), r21=200000, r30=50000, r48=110000, r49=-60000)
    assert "RC_INPUT_VAT_MISMATCH" not in codes(findings)

  def test_accepts_2647_as_the_mirror(self) -> None:
    assert "RC_INPUT_VAT_MISMATCH" not in codes(check(debits(a2647=50000), r24=200000, r30=50000, r48=50000))

  def test_warns_on_a_partial_shortfall_the_aggregate_cannot_see(self) -> None:
    rutor = {"r21": 200000, "r30": 50000, "r48": 80000, "r49": -30000}
    assert "RC_INPUT_VAT_MISMATCH" not in codes(check(**rutor))
    finding = found(check(debits(a2641=60000, a2645=20000), **rutor), "RC_INPUT_VAT_MISMATCH")
    assert finding["status"] == "WARNING"
    assert "30 000 kr saknas" in text(finding)

  def test_a_declaration_without_reverse_charge_is_untouched(self) -> None:
    rutor = {"r05": 400000, "r10": 100000, "r48": 60000, "r49": 40000}
    assert check(debits(a2641=60000), **rutor) == []
    assert check(**rutor) == []

  def test_2649_is_no_reverse_charge_input(self) -> None:
    findings = check(debits(a2649=50000), r21=200000, r30=50000, r48=50000)
    assert found(findings, "RC_INPUT_VAT_MISMATCH")["status"] == "WARNING"

  def test_credits_on_the_input_accounts_are_netted(self) -> None:
    findings = check({"2645": {"debit": 50000, "credit": 30000}}, r21=200000, r30=50000, r48=20000, r49=30000)
    finding = found(findings, "RC_INPUT_VAT_MISMATCH")
    assert finding["status"] == "WARNING"
    assert "30 000 kr saknas" in text(finding)


class TestSummaMoms:
  def test_a_ruta_49_off_the_canonical_formula_is_an_error(self) -> None:
    assert found(check(r10=100, r48=20, r49=99), "SUMMA_MOMS_DRIFT")["status"] == "ERROR"

  def test_drift_of_ore_is_ignored(self) -> None:
    assert "SUMMA_MOMS_DRIFT" not in codes(check(r10=100.30, r48=20.10, r49=80.20))


class TestSalesPair:
  def test_taxable_sales_without_output_vat(self) -> None:
    finding = found(check(r05=10000), "TAXABLE_SALES_WITHOUT_OUTPUT")
    assert finding["status"] == "ERROR"
    assert "försäljning" in finding["message"]
    assert "utgående moms" in finding["message"]

  def test_uttag_without_output_vat(self) -> None:
    assert found(check(r06=5000), "TAXABLE_SALES_WITHOUT_OUTPUT")["status"] == "ERROR"

  def test_sales_with_their_output_vat_are_silent(self) -> None:
    assert not {"TAXABLE_SALES_WITHOUT_OUTPUT", "SALES_OUTPUT_VAT_SHORTFALL"} & {*codes(check(r05=10000, r10=2500, r49=2500))}

  def test_output_vat_without_a_sales_base(self) -> None:
    finding = found(check(r10=2500, r49=2500), "OUTPUT_VAT_WITHOUT_SALES_BASE")
    assert finding["status"] == "ERROR"
    assert "momspliktiga intäktskonton" in finding["message"]
    assert "Standard moms" in finding["message"]
    assert "3001/3002/3003" not in finding["message"]

  def test_output_vat_above_what_the_sales_imply_is_silent(self) -> None:
    """VMB (2616) and frivillig uthyrning (2613) feed ruta 10 with no base in 05-08: neither the binary pair nor the
    proportional warning may fire."""
    silent = {"TAXABLE_SALES_WITHOUT_OUTPUT", "OUTPUT_VAT_WITHOUT_SALES_BASE", "SALES_OUTPUT_VAT_SHORTFALL"}
    assert not silent & {*codes(check(r05=100000, r10=125000, r49=125000))}


class TestSalesOutputVatShortfall:
  def test_warns_when_the_sales_imply_more_output_vat_than_declared(self) -> None:
    findings = check(r05=400000, r10=98000, r49=98000)
    finding = found(findings, "SALES_OUTPUT_VAT_SHORTFALL")
    assert finding["status"] == "WARNING"
    assert "saknar" in finding["message"]
    assert "periodisering" in finding["message"]
    assert "TAXABLE_SALES_WITHOUT_OUTPUT" not in codes(findings)
    assert {f["status"] for f in findings} == {"WARNING"}

  def test_an_exact_mixed_rate_declaration_is_silent(self) -> None:
    assert check(r05=170000, r10=25000, r11=6000, r12=1200, r49=32200) == []

  def test_absorbs_drift_inside_half_a_percent(self) -> None:
    assert "SALES_OUTPUT_VAT_SHORTFALL" not in codes(check(r05=100040, r10=25000, r49=25000))

  def test_warns_just_outside_half_a_percent(self) -> None:
    assert found(check(r05=100600, r10=25000, r49=25000), "SALES_OUTPUT_VAT_SHORTFALL")["status"] == "WARNING"

  def test_the_one_krona_floor_at_a_small_base(self) -> None:
    assert "SALES_OUTPUT_VAT_SHORTFALL" not in codes(check(r05=100.8, r10=25, r49=25))
    assert found(check(r05=104, r10=25, r49=25), "SALES_OUTPUT_VAT_SHORTFALL")["status"] == "WARNING"

  def test_leaves_the_absence_of_output_vat_to_the_error(self) -> None:
    findings = check(r05=10000)
    assert found(findings, "TAXABLE_SALES_WITHOUT_OUTPUT")["status"] == "ERROR"
    assert "SALES_OUTPUT_VAT_SHORTFALL" not in codes(findings)


class TestImportPair:
  PAIR = frozenset({"IMPORT_BASE_WITHOUT_OUTPUT", "IMPORT_OUTPUT_WITHOUT_BASE"})

  def test_an_import_base_without_output_vat(self) -> None:
    assert found(check(r50=10000), "IMPORT_BASE_WITHOUT_OUTPUT")["status"] == "ERROR"

  def test_import_output_vat_without_a_base(self) -> None:
    assert found(check(r60=2500, r48=2500), "IMPORT_OUTPUT_WITHOUT_BASE")["status"] == "ERROR"

  def test_both_halves_present_are_silent(self) -> None:
    assert not self.PAIR & {*codes(check(r50=10000, r60=2500, r48=2500))}

  def test_a_mixed_rate_import_is_silent(self) -> None:
    assert not self.PAIR & {*codes(check(r50=170000, r60=25000, r61=6000, r62=1200, r48=32200))}

  def test_only_part_of_the_base_carries_output_vat(self) -> None:
    finding = found(check(r50=500000, r60=100000, r48=100000), "IMPORT_BASE_WITHOUT_OUTPUT")
    assert finding["status"] == "ERROR"
    assert "saknar utgående moms" in finding["message"]

  def test_the_base_is_only_partially_reported(self) -> None:
    finding = found(check(r50=400000, r60=125000, r48=125000), "IMPORT_OUTPUT_WITHOUT_BASE")
    assert finding["status"] == "ERROR"
    assert "saknas" in finding["message"]

  def test_a_base_short_inside_the_tolerance_is_silent(self) -> None:
    assert not self.PAIR & {*codes(check(r50=497501, r60=125000, r48=125000))}

  def test_a_base_short_just_outside_the_tolerance(self) -> None:
    assert found(check(r50=497000, r60=125000, r48=125000), "IMPORT_OUTPUT_WITHOUT_BASE")["status"] == "ERROR"

  def test_a_base_excess_inside_the_tolerance_is_silent(self) -> None:
    assert "IMPORT_BASE_WITHOUT_OUTPUT" not in codes(check(r50=502499, r60=125000, r48=125000))

  def test_a_base_excess_just_outside_the_tolerance(self) -> None:
    assert found(check(r50=503000, r60=125000, r48=125000), "IMPORT_BASE_WITHOUT_OUTPUT")["status"] == "ERROR"

  def test_a_negative_base_with_rutor_60_62_empty(self) -> None:
    """crm#1348: an earlier import moved off 4545 in a later period, its importmoms left where it was (FK005)."""
    findings = check(r21=4000, r30=1000, r48=1500, r49=-500, r50=-1200.5)
    assert [(f["code"], f["status"]) for f in findings] == [("IMPORT_BASE_WITHOUT_OUTPUT", "ERROR")]
    assert "-1 200 kr" in text(findings[0])
    assert "FK005" in findings[0]["message"]
    assert "storno" in findings[0]["message"]
    assert is_filing_blocked(findings)

  def test_negative_importmoms_with_ruta_50_empty(self) -> None:
    findings = check(r60=-250, r48=-250)
    assert [(f["code"], f["status"]) for f in findings] == [("IMPORT_OUTPUT_WITHOUT_BASE", "ERROR")]
    assert "FK006" in findings[0]["message"]

  def test_an_import_credited_in_full_is_silent(self) -> None:
    assert check(r50=-1000, r60=-250, r48=-250) == []

  def test_importmoms_netting_to_zero_beside_an_empty_ruta_50(self) -> None:
    assert found(check(r60=100, r61=-100), "IMPORT_OUTPUT_WITHOUT_BASE")["status"] == "ERROR"

  def test_a_ruta_50_of_ore_only_is_no_amount(self) -> None:
    assert check(r50=0.8) == []
    assert check(r50=-0.8) == []

  def test_a_whole_krona_base_the_tolerance_floor_would_absorb(self) -> None:
    finding = found(check(r50=1), "IMPORT_BASE_WITHOUT_OUTPUT")
    assert finding["status"] == "ERROR"
    assert "2615/2625/2635" in finding["message"]

  def test_the_one_krona_floor_at_a_small_base(self) -> None:
    assert "IMPORT_BASE_WITHOUT_OUTPUT" not in codes(check(r50=100.5, r60=25, r48=25))
    assert found(check(r50=102, r60=25, r48=25), "IMPORT_BASE_WITHOUT_OUTPUT")["status"] == "ERROR"


def test_a_deeply_broken_declaration_gets_every_finding() -> None:
  found_codes = {*codes(check(r05=10000, r30=2500, r50=5000, r49=2500))}
  assert {"TAXABLE_SALES_WITHOUT_OUTPUT", "RC_BASIS_MISSING", "IMPORT_BASE_WITHOUT_OUTPUT"} <= found_codes


class TestPresence:
  """FK001-FK004 test whether an amount is filed, whatever its sign (#83)."""

  def test_a_negative_sales_base_with_rutor_10_12_empty(self) -> None:
    findings = check(r05=-2000.4)
    assert [(f["code"], f["status"]) for f in findings] == [("TAXABLE_SALES_WITHOUT_OUTPUT", "ERROR")]
    for part in ("FK001", "ruta 05 -2 000 kr", "kreditfaktura"):
      assert part in text(findings[0])
    assert "4.1.1.5" in text(findings[0], "detail")
    assert is_filing_blocked(findings)

  def test_negative_output_vat_with_rutor_05_08_empty(self) -> None:
    findings = check(r10=-500, r49=-500)
    assert [(f["code"], f["status"]) for f in findings] == [("OUTPUT_VAT_WITHOUT_SALES_BASE", "ERROR")]
    assert "FK002" in text(findings[0])
    assert "ruta 10 -500 kr" in text(findings[0])

  def test_a_negative_reverse_charge_basis_with_rutor_30_32_empty(self) -> None:
    findings = check(r21=-4000)
    assert [(f["code"], f["status"]) for f in findings] == [("RC_OUTPUT_MISSING", "ERROR")]
    assert "FK003" in text(findings[0])
    assert "storno" in text(findings[0])
    assert is_filing_blocked(findings)

  def test_negative_fiktiv_moms_with_rutor_20_24_empty(self) -> None:
    findings = check(r30=-1000, r48=-1000)
    assert [(f["code"], f["status"]) for f in findings] == [("RC_BASIS_MISSING", "ERROR")]
    assert "FK004" in text(findings[0])
    assert "ruta 30 -1 000 kr" in text(findings[0])

  def test_both_halves_credited_in_full_are_silent(self) -> None:
    assert check(r05=-1000, r10=-250, r49=-250) == []
    assert check(r21=-4000, r30=-1000, r48=-1000) == []

  def test_fiktiv_moms_netting_to_zero_beside_empty_rutor_20_24(self) -> None:
    finding = found(check(r30=120, r31=-120), "RC_BASIS_MISSING")
    assert finding["status"] == "ERROR"
    assert "FK004" in text(finding)
    assert "ruta 30 120 kr, ruta 31 -120 kr" in text(finding)

  def test_a_sales_base_whose_output_vat_is_ore_only(self) -> None:
    findings = check(r05=4, r10=0.9, r49=0.9)
    assert codes(findings) == ["TAXABLE_SALES_WITHOUT_OUTPUT"]
    assert "FK001" in text(findings[0])

  def test_a_negative_side_of_ore_only_is_silent(self) -> None:
    assert check(r05=-0.8) == []
    assert check(r10=-0.8, r49=-0.8) == []
    assert check(r21=-0.8) == []
    assert check(r30=-0.8, r48=-0.8) == []
    assert check(r21=0.8) == []

  def test_positive_sides_keep_the_proportional_and_binary_messages(self) -> None:
    reverse_charge, sales = check(r30=2500, r48=2500)[0], check(r05=10000)[0]
    assert reverse_charge["code"] == "RC_BASIS_MISSING"
    assert reverse_charge["message"].startswith("Omvänd moms utan underlag")
    assert sales["code"] == "TAXABLE_SALES_WITHOUT_OUTPUT"
    assert sales["message"].startswith("Du har redovisat momspliktig försäljning")


class TestMomsUnderOneKrona:
  """crm#1822: the moms is booked, only the whole-krona rule empties its rutor. It still blocks, but nothing is to be
  corrected in the books."""

  def test_fk003_names_the_booked_moms_and_says_not_to_correct_the_books(self) -> None:
    findings = check(r21=3, r30=0.75, r48=0.75)
    assert [(f["code"], f["status"], f.get("belowOneKrona")) for f in findings] == [("RC_OUTPUT_MISSING", "ERROR", True)]
    assert is_filing_blocked(findings)
    message = text(findings[0])
    for part in (
      *("FK003", "ruta 21 3 kr", "ruta 30 0,75 kr", "under en krona", "hela kronor", "momsen saknas inte i bokföringen"),
      *("inget verifikat ska rättas", "Kontakta Skatteverket"),
    ):
      assert part in message
    assert "Kontrollera att fiktiv moms är bokförd" not in message
    assert "är tomma." not in message
    assert "4.1.1.5" in text(findings[0], "detail")

  def test_fk003_at_12_and_6_percent_and_for_a_credited_purchase(self) -> None:
    at_12, at_6 = check(r21=8, r31=0.96, r48=0.96)[0], check(r20=16, r32=0.96, r48=0.96)[0]
    assert at_12.get("belowOneKrona") is True
    assert "ruta 31 0,96 kr" in text(at_12)
    assert at_6.get("belowOneKrona") is True
    credited = check(r21=-3, r30=-0.75, r48=-0.75)
    assert [(f["code"], f.get("belowOneKrona")) for f in credited] == [("RC_OUTPUT_MISSING", True)]
    assert "storno" not in text(credited[0])

  def test_fk001_output_vat_of_ore_on_a_sale_of_a_few_kronor(self) -> None:
    finding = check(r05=4, r10=0.9, r49=0.9)[0]
    assert (finding["code"], finding.get("belowOneKrona")) == ("TAXABLE_SALES_WITHOUT_OUTPUT", True)
    assert "ruta 10 0,90 kr" in text(finding)
    assert "momsen saknas inte i bokföringen" in text(finding)
    assert "Kontrollera att utgående moms är bokförd" not in text(finding)

  def test_fk005_importmoms_of_ore_on_an_import_of_a_few_kronor(self) -> None:
    findings = check(r50=3, r60=0.75, r48=0.75)
    assert [(f["code"], f["status"], f.get("belowOneKrona")) for f in findings] == [("IMPORT_BASE_WITHOUT_OUTPUT", "ERROR", True)]
    for part in ("FK005", "ruta 60 0,75 kr", "momsen saknas inte i bokföringen"):
      assert part in text(findings[0])
    assert "Kontrollera att importmoms är bokförd" not in text(findings[0])

  def test_no_moms_booked_at_all_keeps_the_ordinary_cause(self) -> None:
    finding = check(r21=-4000)[0]
    assert "belowOneKrona" not in finding
    assert "är tomma" in text(finding)
    assert "storno" in text(finding)

  def test_ore_that_do_not_belong_to_the_basis_keep_the_ordinary_cause(self) -> None:
    far = check(r21=-4000, r30=-0.75, r48=-0.75)[0]
    assert far["code"] == "RC_OUTPUT_MISSING"
    assert "belowOneKrona" not in far
    assert "storno" in text(far)
    opposite = check(r21=-3, r30=0.4, r48=0.4)[0]
    assert opposite["code"] == "RC_OUTPUT_MISSING"
    assert "belowOneKrona" not in opposite

  def test_a_whole_krona_of_moms_beside_a_basis_of_ore_is_never_marked(self) -> None:
    findings = check(r21=0.8, r30=1, r48=1)
    assert findings
    assert all("belowOneKrona" not in f for f in findings)


class TestRevenueAccountWithoutRuta:
  """#3387: 2 812,50 kr of moms on ruta 10 against 10 000 kr on ruta 05, for 1 250 kr booked on an unconfigured account:
  every rutor-level check is green."""

  RUTOR = {"r05": 10000, "r10": 2812.5, "r49": 2812.5}

  def test_is_silent_without_the_account_list(self) -> None:
    assert check(**self.RUTOR) == []
    assert check(None, {"revenueAccountsWithoutRuta": []}, **self.RUTOR) == []

  def test_warns_naming_the_account_and_does_not_block(self) -> None:
    accounts = [{"account_number": "3543", "account_name": "Faktureringsavgift", "amount": 1250}]
    findings = check(None, {"revenueAccountsWithoutRuta": accounts}, **self.RUTOR)  # type: ignore[typeddict-item]
    assert [(f["code"], f["status"], f.get("rutor")) for f in findings] == [("REVENUE_ACCOUNT_WITHOUT_RUTA", "WARNING", ["ruta05", "ruta42"])]
    for part in ("Intäktskontot 3543 Faktureringsavgift (1 250,00 kr)", "Kontoplanen", "momskod", "ruta 05"):
      assert part in text(findings[0])
    assert "hindrar inte inlämning" in text(findings[0], "detail")
    assert not is_filing_blocked(findings)

  def test_names_at_most_five_accounts_and_counts_the_rest(self) -> None:
    accounts = [{"account_number": str(n), "account_name": f"Konto {n}", "amount": 100} for n in range(3510, 3580, 10)]
    message = text(check(None, {"revenueAccountsWithoutRuta": accounts}, **self.RUTOR)[0])  # type: ignore[typeddict-item]
    assert message.startswith("7 intäktskonton")
    assert "3550 Konto 3550" in message
    assert "3560 Konto 3560" not in message
    assert "och 2 till" in message

  def test_keeps_a_net_debit_balance_with_its_sign(self) -> None:
    accounts = [{"account_number": "3731", "account_name": "", "amount": -500}]
    message = text(check(None, {"revenueAccountsWithoutRuta": accounts}, **self.RUTOR)[0])  # type: ignore[typeddict-item]
    assert "Intäktskontot 3731 (-500,00 kr)" in message

  def test_sits_after_the_sales_checks(self) -> None:
    accounts = [{"account_number": "3543", "account_name": "X", "amount": 1}]
    findings = check(None, {"revenueAccountsWithoutRuta": accounts}, r05=10000)  # type: ignore[typeddict-item]
    assert codes(findings) == ["TAXABLE_SALES_WITHOUT_OUTPUT", "REVENUE_ACCOUNT_WITHOUT_RUTA"]


class TestVatAccountWithoutRuta:
  """Moms on 2617/2644 from a chart before BAS 2026 is missing from the rutor and ruta 49 alike."""

  RUTOR = {"r48": 500, "r49": -500}

  def test_is_silent_without_the_account_list(self) -> None:
    assert check(**self.RUTOR) == []
    assert check(None, {"vatAccountsWithoutRuta": []}, **self.RUTOR) == []

  def test_warns_naming_the_account_and_does_not_block(self) -> None:
    accounts = [{"account_number": "2617", "account_name": "Utg moms omvänd skattskyldighet", "amount": 2500}]
    findings = check(None, {"vatAccountsWithoutRuta": accounts}, **self.RUTOR)  # type: ignore[typeddict-item]
    assert [(f["code"], f["status"], f.get("rutor")) for f in findings] == [("VAT_ACCOUNT_WITHOUT_RUTA", "WARNING", ["ruta49"])]
    for part in ("Momskontot 2617 Utg moms omvänd skattskyldighet (2 500,00 kr)", "momsruta", "OSS"):
      assert part in text(findings[0])
    assert "hindrar inte inlämning" in text(findings[0], "detail")
    assert not is_filing_blocked(findings)

  def test_names_several_accounts_in_one_finding(self) -> None:
    accounts = [{"account_number": "2617", "account_name": "A", "amount": 2500}, {"account_number": "2644", "account_name": "B", "amount": 2000}]
    message = text(check(None, {"vatAccountsWithoutRuta": accounts}, **self.RUTOR)[0])  # type: ignore[typeddict-item]
    assert message.startswith("2 momskonton")
    assert "2644 B" in message

  def test_follows_the_revenue_accounts(self) -> None:
    context: Any = {
      "revenueAccountsWithoutRuta": [{"account_number": "3543", "account_name": "X", "amount": 1}],
      "vatAccountsWithoutRuta": [{"account_number": "2617", "account_name": "Y", "amount": 1}],
    }
    assert codes(check(None, context, **self.RUTOR)) == ["REVENUE_ACCOUNT_WITHOUT_RUTA", "VAT_ACCOUNT_WITHOUT_RUTA"]


class TestKontantmetodCutoff:
  """#3440: a WARNING while the year-end cut-off is incomplete, never a gate."""

  def test_is_silent_without_facts_and_when_the_cutoff_is_complete(self) -> None:
    assert check() == []
    assert check(None, {"kontantmetodCutoff": {"incompleteYearEnds": [], "legacyCutoffPeriodEnds": []}}) == []

  @pytest.mark.parametrize(
    ("facts", "code", "part"),
    [
      ({"incompleteYearEnds": [{"fiscal_period_id": "fp-1", "period_end": "2026-12-31"}]}, "KONTANTMETOD_CUTOFF_INCOMPLETE", "2026-12-31"),
      ({"unavailable": True}, "KONTANTMETOD_CUTOFF_INCOMPLETE", "kunde inte köras"),
      ({"legacyCutoffPeriodEnds": ["2025-12-31"]}, "LEGACY_KONTANTMETOD_VANDNING", "Makulera inte vändningarna"),
    ],
    ids=["an incomplete year end", "the check could not run", "a legacy cut-off"],
  )
  def test_warns_without_blocking(self, facts: dict[str, Any], code: str, part: str) -> None:
    findings = check(None, {"kontantmetodCutoff": {"incompleteYearEnds": [], "legacyCutoffPeriodEnds": [], **facts}})  # type: ignore[typeddict-item]
    assert [(f["code"], f["status"]) for f in findings] == [(code, "WARNING")]
    assert part in text(findings[0])
    assert not is_filing_blocked(findings)
