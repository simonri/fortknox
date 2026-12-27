"""Which ruta an account and a line reach, without a ledger: the pure cases of src/lib/reports/__tests__/vat-declaration.test.ts and
vat-declaration-customer-loss.test.ts, with revenue-account-needs-vat-code.test.ts and vat-invoice-deferral.test.ts."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices import service as invoices_service
from api.reports.vat_declaration import (
  DeclarationLine,
  DeferralShare,
  customer_loss_vat_adjustment,
  fetch_invoice_deferral_shares,
  rc_input_totals_from_declaration,
  read_deferred_sale_lines,
  revenue_account_needs_vat_code,
  revenue_accounts_without_ruta,
  rutor_from_totals,
  vat_accounts_without_ruta,
)
from api.reports.vat_declaration_checks import run_vat_declaration_checks
from api.reports.vat_revenue_accounts import classify_vat_accounts


def totals(**accounts: float) -> dict[str, dict[str, Decimal]]:
  """Per-account totals, debit positive: totals(_3001=-1000)."""
  return {
    number.removeprefix("_"): {"debit": max(Decimal(str(amount)), Decimal(0)), "credit": max(-Decimal(str(amount)), Decimal(0))}
    for number, amount in accounts.items()
  }


def own(**boxes: str) -> dict[str, Any]:
  """Accounts the company put in a ruta itself: own(_3041="ruta05 credit")."""
  mapped = {number.removeprefix("_"): dict(zip(("box", "side"), box.split(), strict=True)) for number, box in boxes.items()}
  return {"mappingByAccount": mapped, "explicitAccounts": set(mapped)}


def filled(rutor: dict[str, Decimal]) -> dict[str, Decimal]:
  return {ruta: amount for ruta, amount in rutor.items() if amount != 0}


class TestRutorFromTotals:
  @pytest.mark.parametrize(
    ("ledger", "accounts", "rutor"),
    [
      pytest.param(totals(_3041=-1000), own(_3041="ruta05 credit"), {"ruta05": 1000}, id="a sales account of the company's own"),
      pytest.param(totals(_4056=1000), own(_4056="ruta20 debit"), {"ruta20": 1000}, id="an EU purchase account of its own"),
      pytest.param(totals(_3001=-1000), own(_3001="ruta42 credit"), {"ruta42": 1000}, id="its treatment replaces the BAS ruta"),
      pytest.param(totals(_3107=-250000, _4512=250000), None, {"ruta37": 250000, "ruta38": 250000}, id="both sides of trepartshandel"),
      pytest.param(totals(_3107=-250000), None, {"ruta38": 250000}, id="trepartshandel carries no moms and no EU supply"),
      pytest.param(totals(_3057=-90000), own(_3057="ruta38 credit"), {"ruta38": 90000}, id="trepartshandel on an EU-BAS 97 account"),
      pytest.param(
        totals(_3910=-40000, _4540=120000),
        own(_3910="ruta06 credit", _4540="ruta50 debit"),
        {"ruta06": 40000, "ruta50": 120000},
        id="uttag and import base off the BAS numbers",
      ),
      pytest.param(totals(_3231=-100000, _3232=-10000, _3233=0), None, {"ruta41": 110000}, id="reverse charge sales are only in ruta 41"),
      pytest.param(
        totals(_2615=-1000, _2617=-250, _2614=-100, _2641=1350),
        own(_2615="ruta30 credit", _2617="ruta30 credit"),
        {"ruta30": 1350, "ruta48": 1350},
        id="a momsruta of its own empties the BAS ruta of the account",
      ),
      pytest.param(totals(_2611=-0.001, _3001=-0.004), None, {}, id="amounts below an öre"),
    ],
  )
  def test_the_rutor_of(self, ledger: dict[str, Any], accounts: dict[str, Any] | None, rutor: dict[str, int]) -> None:
    assert filled(rutor_from_totals(ledger, accounts)) == rutor

  def test_only_reverse_charge_sales_pass_the_sales_checks(self) -> None:
    assert run_vat_declaration_checks(rutor_from_totals(totals(_3231=-50000))) == []


class TestRcInputTotalsFromDeclaration:
  def test_is_the_pair_by_account(self) -> None:
    pair = {"2645": {"debit": 1250, "credit": 0}, "2647": {"debit": 0, "credit": 0}}
    assert rc_input_totals_from_declaration({"rcInputAccountTotals": pair}) == pair

  def test_is_none_not_empty_when_the_pair_is_absent(self) -> None:
    assert rc_input_totals_from_declaration({}) is None


def row(number: str, name: str, **stored: Any) -> dict[str, Any]:
  return {"account_number": number, "account_name": name, "default_vat_rate": None, "default_vat_treatment": None, **stored}


class TestAccountsWithoutARuta:
  def test_reads_each_moms_account_on_its_own_side(self) -> None:
    names = {"2644": "Ing moms omvänd", "2617": "Utg moms omvänd", "2611": "Utg moms 25 %", "2643": "Ing moms blandad"}
    assert vat_accounts_without_ruta(totals(_2617=-2500, _2644=2000, _2611=-999, _2643=0), {"unconfiguredVatAccounts": names}) == [
      {"account_number": "2617", "account_name": "Utg moms omvänd", "amount": 2500},
      {"account_number": "2644", "account_name": "Ing moms omvänd", "amount": 2000},
    ]

  def test_names_nothing_without_a_resolution(self) -> None:
    assert vat_accounts_without_ruta(totals(_2617=-1), {}) == []
    assert revenue_accounts_without_ruta(totals(_3543=-1), {}) == []

  # Every way the chart is read for a class 3 account.
  CHART = (
    row("3001", "Försäljning"),
    row("3105", "Export"),
    row("3521", "Fakturerade frakter EU"),
    row("3540", "Faktureringsavgifter"),
    row("3543", "Faktureringsavgift"),
    row("3011", "Försäljning tjänster inom Sverige, 25 % moms"),
    row("3012", "Försäljning", default_vat_rate=Decimal("0.12")),
    row("3013", "Momsfri", default_vat_rate=Decimal(0)),
    row("3211", "VMB", default_vat_rate=Decimal("0.25")),
    row("3550", "Avgift", default_vat_treatment="standard_25"),
    row("3551", "OSS", default_vat_treatment="oss"),
    row("3990", "Övriga intäkter"),
  )

  @pytest.mark.parametrize("stored", CHART, ids=lambda stored: stored["account_number"])
  def test_lists_an_account_exactly_when_no_ruta_sums_it_and_nothing_classifies_it(self, stored: dict[str, Any]) -> None:
    dynamic = classify_vat_accounts([{**of, "account_class": 3, "vat_box": None} for of in self.CHART])
    ledger = totals(**{f"_{stored['account_number']}": -1000})
    configured = stored["default_vat_rate"] is not None or stored["default_vat_treatment"] is not None
    listed = revenue_accounts_without_ruta(ledger, dynamic)
    assert bool(listed) == (not configured and not filled(rutor_from_totals(ledger, dynamic)))

  def test_lists_a_bas_number_with_a_momsruta_the_declaration_never_sums(self) -> None:
    dynamic = classify_vat_accounts([{**of, "account_class": 3, "vat_box": None} for of in self.CHART])
    ledger = totals(_3521=-400)
    assert filled(rutor_from_totals(ledger, dynamic)) == {}
    assert revenue_accounts_without_ruta(ledger, dynamic) == [{"account_number": "3521", "account_name": "Fakturerade frakter EU", "amount": 400}]


class TestRevenueAccountNeedsVatCode:
  @pytest.mark.parametrize(
    ("stored", "needs"),
    [
      pytest.param(row("3001", "Försäljning inom Sverige, 25 % moms"), False, id="summed by number"),
      pytest.param(row("3000", "Försäljning inom Sverige"), False, id="3000"),
      pytest.param(row("3004", "Försäljning inom Sverige, momsfri"), False, id="3004"),
      pytest.param(row("3308", "Försäljning tjänster till annat EU-land"), False, id="3308"),
      pytest.param(row("3011", "Försäljning varor, 25 % moms"), False, id="number and name give the rate"),
      pytest.param(row("3540", "Faktureringsavgifter", default_vat_rate=Decimal("0.25")), False, id="a rate is set"),
      pytest.param(row("3040", "Konsulttjänster", default_vat_treatment="standard_25"), False, id="a momskod is set"),
      pytest.param(row("3740", "Öres- och kronutjämning"), False, id="öresutjämning is no turnover"),
      pytest.param(row("3960", "Valutakursvinster"), False, id="nor is a valutakursvinst"),
      pytest.param(row("3040", "Konsulttjänster"), True, id="nothing places it"),
      pytest.param(row("3540", "Faktureringsavgifter"), True, id="nor 3540"),
      pytest.param(row("3540", "Faktureringsavgifter 25 % moms"), True, id="a rate in the name alone is not read"),
      pytest.param(row("4010", "Inköp material"), False, id="class 4"),
      pytest.param(row("3040", "Konsulttjänster", account_class=4), False, id="a stored class wins over the number"),
    ],
  )
  def test_needs(self, stored: dict[str, Any], needs: bool) -> None:
    assert revenue_account_needs_vat_code(stored) is needs

  def test_agrees_with_what_the_declaration_names(self) -> None:
    names = {"3001": "Försäljning inom Sverige, 25 % moms", "3040": "Konsulttjänster", "3740": "Öres- och kronutjämning"}
    warned = revenue_accounts_without_ruta(totals(**{f"_{number}": -1000 for number in names}), {"unconfiguredRevenueAccounts": names})
    needing = [number for number, name in names.items() if revenue_account_needs_vat_code(row(number, name))]
    assert [account["account_number"] for account in warned] == needing == ["3040"]


def share(moms_account: str, rate: int, vat: int, base: int) -> dict[str, Any]:
  return {"account": moms_account, "rate": rate, "vat": vat, "base": base}


def decision(kind: str, *shares: dict[str, Any], **stored: Any) -> dict[str, Any]:
  return {"kind": kind, "vat_by_rate": list(shares), **stored}


class TestCustomerLossVatAdjustment:
  AT_25, AT_12 = share("2611", 25, 125, 500), share("2621", 12, 12, 100)
  BOTH = (AT_25, AT_12)

  def test_a_loss_lowers_ruta_05_per_rate_and_a_recovery_raises_it(self) -> None:
    assert filled(customer_loss_vat_adjustment([decision("confirmed", *self.BOTH)])) == {"ruta05": -600, "base25": -500, "base12": -100}
    assert customer_loss_vat_adjustment([decision("recovered", *self.BOTH)])["ruta05"] == 600

  def test_an_annulment_undoes_a_decision_and_a_reserve_moves_nothing(self) -> None:
    decisions = [
      decision("annulled", *self.BOTH, reversed_kind="confirmed"),
      decision("annulled", self.AT_25, reversed_kind="recovered"),
      decision("doubtful", *self.BOTH),
      decision("annulled", *self.BOTH, reversed_kind="doubtful"),
    ]
    assert customer_loss_vat_adjustment(decisions)["ruta05"] == 100

  def test_each_base_leaves_the_ruta_its_sale_was_declared_in(self) -> None:
    """Hyra (2613) from ruta 08, vinstmarginal (2616) from 07, uttag (2612) from 06, any other sale from 05."""
    shares = (share("2613", 25, 250, 1000), share("2616", 25, 50, 200), share("2612", 25, 25, 100), share("2631", 6, 6, 100))
    adjustment = customer_loss_vat_adjustment([decision("confirmed", *shares)])
    assert filled(adjustment) == {"ruta05": -100, "ruta06": -100, "ruta07": -200, "ruta08": -1000, "base6": -100}

  def test_a_loss_without_moms_moves_nothing(self) -> None:
    assert filled(customer_loss_vat_adjustment([decision("confirmed")])) == {}

  def test_the_net_recoveries_put_on_3950(self) -> None:
    assert customer_loss_vat_adjustment([decision("recovered", net_amount=400)])["recovered_net"] == 400
    decisions = [
      decision("recovered", *self.BOTH, net_amount=Decimal("600.00")),
      decision("annulled", *self.BOTH, net_amount=600, reversed_kind="recovered"),
      decision("confirmed", *self.BOTH, net_amount=600),
      decision("annulled", *self.BOTH, net_amount=600, reversed_kind="confirmed"),
    ]
    assert customer_loss_vat_adjustment(decisions)["recovered_net"] == 0


INVOICE = "11111111-1111-4111-8111-111111111111"


def line(number: str, debit: float | str, credit: float | str) -> DeclarationLine:
  return {"account_number": number, "debit_amount": Decimal(debit), "credit_amount": Decimal(credit)}


def part(target: str, deferred: float | str, accrued: float | str = 0) -> DeferralShare:
  return {"target_account": target, "share": Decimal(deferred), "accrued_share": Decimal(accrued)}


def rutor_of(lines: Sequence[DeclarationLine], *parts: DeferralShare) -> dict[str, Decimal]:
  """The rutor of one verifikat whose interim lines are read by `parts`."""
  ledger: dict[str, dict[str, Decimal]] = {}
  for read in read_deferred_sale_lines(INVOICE, lines, {INVOICE: parts}):
    total = ledger.setdefault(read["account_number"], {"debit": Decimal(0), "credit": Decimal(0)})
    total["debit"] += read["debit_amount"]
    total["credit"] += read["credit_amount"]
  return {ruta: amount for ruta, amount in filled(rutor_from_totals(ledger)).items() if ruta != "ruta49"}


class TestReadDeferredSaleLines:
  """A periodiserad invoice line is the sale its moms is declared with (crm#1919). The invoice: 25 %, 4 000 on 3001 and 12 000 on
  2970."""

  LINES = (line("1510", 20000, 0), line("2970", 0, 12000), line("3001", 0, 4000), line("2611", 0, 4000))

  def test_a_deferred_line_is_the_sale_on_its_revenue_account(self) -> None:
    assert rutor_of(self.LINES, part("3001", 1)) == {"ruta05": 16000, "ruta10": 4000}
    assert rutor_of(self.LINES) == {"ruta05": 4000, "ruta10": 4000}

  def test_a_kreditfaktura_has_its_own_sign(self) -> None:
    credit = [line(of["account_number"], str(of["credit_amount"]), str(of["debit_amount"])) for of in self.LINES]
    assert rutor_of(credit, part("3001", 1)) == {"ruta05": -16000, "ruta10": -4000}

  def test_two_deferrals_share_an_account_by_their_parts(self) -> None:
    assert rutor_of(self.LINES, part("3001", "0.75"), part("3913", "0.125")) == {"ruta05": 13000, "ruta08": 1500, "ruta10": 4000}

  def test_a_release_is_nothing(self) -> None:
    assert rutor_of([line("2970", 2000, 0), line("3001", 0, 2000)], part("3001", 1)) == {}

  def test_a_deferral_moved_to_another_29xx_account(self) -> None:
    moved = [line("2971", 0, 12000) if of["account_number"] == "2970" else of for of in self.LINES]
    assert rutor_of(moved, part("3001", 1)) == {"ruta05": 16000, "ruta10": 4000}

  @pytest.mark.parametrize(
    ("deferred", "credits", "read"),
    [("0.75", ("1.66",), ["1.25"]), ("0.833333333333", ("1500.15", "300.03"), ["1250.12", "250.02"])],
    ids=["exact, not as a double", "at the twelve decimals of the SQL"],
  )
  def test_rounds_each_part_as_the_sql_does(self, deferred: str, credits: tuple[str, ...], read: list[str]) -> None:
    lines = read_deferred_sale_lines(INVOICE, [line("2970", 0, credit) for credit in credits], {INVOICE: [part("3001", deferred)]})
    assert [of for of in lines if of["account_number"] == "3001"] == [line("3001", 0, credit) for credit in read]

  def test_an_accrued_sale_is_read_at_its_accrued_part(self) -> None:
    """October work invoiced in November: the invoice is the sale and October's month nothing."""
    invoice = [line("1510", 10000, 0), line("1790", 0, 8000), line("2611", 0, 2000)]
    assert rutor_of(invoice, part("3001", 0, 1)) == {"ruta05": 8000, "ruta10": 2000}
    assert rutor_of([line("1790", 8000, 0), line("3001", 0, 8000)], part("3001", 0, 1)) == {}
    assert read_deferred_sale_lines(INVOICE, invoice, {INVOICE: [part("3001", 1)]}) == invoice

  def test_an_invoice_that_defers_and_accrues_is_read_per_class(self) -> None:
    parts = (part("3001", 1), part("3913", 0, 1))
    mixed = [line("1510", 22500, 0), line("2970", 0, 6000), line("1790", 0, 10000), line("3001", 0, 2000), line("2611", 0, 4500)]
    assert rutor_of(mixed, *parts) == {"ruta05": 8000, "ruta08": 10000, "ruta10": 4500}
    assert len(read_deferred_sale_lines(INVOICE, mixed, {INVOICE: parts})) == len(mixed) + 2
    lowered = [line("2970", 0, 5000) if of["account_number"] == "2970" else of for of in mixed]
    assert rutor_of(lowered, *parts) == {"ruta05": 7000, "ruta08": 10000, "ruta10": 4500}

  def test_leaves_any_other_verifikat_as_it_is(self) -> None:
    assert read_deferred_sale_lines(INVOICE, self.LINES, {str(uuid4()): [part("3001", 1)]}) == list(self.LINES)


@pytest.mark.asyncio
class TestFetchInvoiceDeferralShares:
  async def test_groups_the_parts_by_verifikat(self, monkeypatch: pytest.MonkeyPatch) -> None:
    other = uuid4()
    parts = [(UUID(INVOICE), part("3001", "0.75")), (UUID(INVOICE), part("3002", "0.25", "0.5")), (other, part("3001", 1))]

    async def answer(*_: Any) -> list[dict[str, Any]]:
      return [{"journal_entry_id": entry, **of} for entry, of in parts]

    monkeypatch.setattr(invoices_service, "vat_invoice_deferral_shares", answer)
    shares = await fetch_invoice_deferral_shares(None, uuid4())  # type: ignore[arg-type]
    assert shares == {INVOICE: [part("3001", "0.75"), part("3002", "0.25", "0.5")], str(other): [part("3001", 1)]}

  async def test_a_failed_read_is_not_no_deferred_sale(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*_: Any) -> None:
      raise RuntimeError("canceling statement due to statement timeout")

    monkeypatch.setattr(invoices_service, "vat_invoice_deferral_shares", fail)
    with pytest.raises(RuntimeError, match="statement timeout"):
      await fetch_invoice_deferral_shares(None, uuid4())  # type: ignore[arg-type]
