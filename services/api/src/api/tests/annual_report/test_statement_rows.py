"""src/lib/bokslut/arsredovisning/__tests__/statement-rows.test.ts: the ÅRL posts of the årsredovisning PDF.

The regression that matters most: no label may carry a BAS account number. A user filed an årsredovisning whose RR and BR listed
per-account rows ("1930 Företagskonto") and Bolagsverket rejected it with "Balansräkning och resultaträkning ska inte innehålla
kontonummer". The rows are the statutory posts from the K2 risbs mapping the iXBRL filing uses, so the two cannot diverge."""

import re
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from api.annual_report.ixbrl.document.statements import (
  K2_BALANSRAKNING_EGET_KAPITAL_SKULDER,
  K2_BALANSRAKNING_TILLGANGAR,
  K2_RESULTATRAKNING,
  K3_BALANSRAKNING_EGET_KAPITAL_SKULDER,
  K3_BALANSRAKNING_TILLGANGAR,
  K3_RESULTATRAKNING,
  HeadingNode,
  StatementNode,
  printed_rows,
)
from api.annual_report.ixbrl.k2_mapper import K2_BR_MAPPINGS, K2_RR_MAPPINGS, ConceptAmounts, StatementTotals, map_trial_balances_to_k2
from api.annual_report.ixbrl.k3_adapters import k3_concept_amounts
from api.annual_report.k3_presentation import to_k3_presentation
from api.annual_report.statement_rows import build_br_rows, build_rr_rows
from api.annual_report.trial_balance import TrialBalancePair
from api.annual_report.types import StatementRow


def tb_row(account: str, name: str, *, debit: int = 0, credit: int = 0) -> Any:
  return {"account_number": account, "account_name": name, "closing_debit": Decimal(debit), "closing_credit": Decimal(credit)}


def pair(balances: list[Any], result: Any, income: list[Any]) -> TrialBalancePair:
  return TrialBalancePair([*balances, result], [*balances, *income])


# 600 000 bank = 50 000 aktiekapital + 250 000 balanserat + 300 000 årets resultat; 520 600 omsättning less 200 000 kostnader and
# 20 600 skatt = 300 000.
CURRENT = pair(
  [tb_row("1930", "Företagskonto", debit=600_000), tb_row("2081", "Aktiekapital", credit=50_000), tb_row("2091", "Balanserad vinst", credit=250_000)],
  tb_row("2099", "Årets resultat", credit=300_000),
  [
    tb_row("3001", "Försäljning varor 25%", credit=520_600),
    tb_row("4310", "Inköp av råvaror och material", debit=200_000),
    tb_row("8910", "Skatt på årets resultat", debit=20_600),
  ],
)
PREVIOUS = pair(
  [tb_row("1930", "Företagskonto", debit=300_000), tb_row("2081", "Aktiekapital", credit=50_000), tb_row("2091", "Balanserad vinst", credit=100_000)],
  tb_row("2099", "Årets resultat", credit=150_000),
  [tb_row("3001", "Försäljning varor 25%", credit=250_000), tb_row("4310", "Inköp av råvaror och material", debit=100_000)],
)
REPORTED_ACCOUNTS = pair(
  [
    tb_row("1250", "Computers", debit=50),
    tb_row("1259", "Accumulated depreciation", credit=10),
    tb_row("1930", "Bank", debit=75),
    tb_row("2081", "Share capital", credit=50),
    tb_row("2650", "VAT settlement account", debit=25),
  ],
  tb_row("2099", "Current-year result", credit=90),
  [tb_row("3010", "Revenue", credit=100), tb_row("7833", "Depreciation of computers", debit=10)],
)


def income(previous: TrialBalancePair | None = None, current: TrialBalancePair = CURRENT) -> list[StatementRow]:
  return build_rr_rows(map_trial_balances_to_k2(current, previous))


def balance(previous: TrialBalancePair | None = None, current: TrialBalancePair = CURRENT) -> Any:
  return build_br_rows(map_trial_balances_to_k2(current, previous))


def labelled(rows: Sequence[StatementRow], label: str) -> StatementRow:
  return next(row for row in rows if row["label"] == label and not row.get("is_heading"))


def keyed(rows: Sequence[StatementRow], key: str) -> list[StatementRow]:
  return [row for row in rows if row.get("semantic_key") == key]


def labels(rows: Sequence[StatementRow]) -> list[str]:
  return [row["label"] for row in rows]


def test_no_rr_or_br_label_contains_a_bas_account_number() -> None:
  sheet = balance(PREVIOUS)
  for label in labels([*income(PREVIOUS), *sheet.assets, *sheet.equity_liabilities]):
    assert not re.search(r"\d{4}", label), label


class TestBuildRrRows:
  def test_renders_account_7833_depreciation_in_the_statutory_expense_post(self) -> None:
    rows = income(current=REPORTED_ACCOUNTS)
    assert labelled(rows, "Av- och nedskrivningar av materiella och immateriella anläggningstillgångar")["current"] == -10

  def test_follows_the_arl_uppstallningsform_order_with_posts_and_subtotals(self) -> None:
    printed = labels(income())
    order = [
      "Rörelseintäkter, lagerförändringar m.m.",
      "Nettoomsättning",
      "Summa rörelseintäkter, lagerförändringar m.m.",
      "Rörelsekostnader",
      "Råvaror och förnödenheter",
      "Summa rörelsekostnader",
      "Rörelseresultat",
      "Summa finansiella poster",
      "Resultat efter finansiella poster",
      "Resultat före skatt",
      "Skatt på årets resultat",
      "Årets resultat",
    ]
    assert [label for label in printed if label in order] == order

  def test_shows_cost_posts_with_a_presentational_minus(self) -> None:
    rows = income()
    assert labelled(rows, "Råvaror och förnödenheter")["current"] == -200_000
    assert labelled(rows, "Skatt på årets resultat")["current"] == -20_600
    assert labelled(rows, "Summa rörelsekostnader")["current"] == -200_000

  def test_skips_zero_posts_but_keeps_nettoomsattning_and_all_subtotals(self) -> None:
    printed = labels(income())
    assert not {"Handelsvaror", "Övriga rörelseintäkter"} & set(printed)
    assert {"Nettoomsättning", "Summa finansiella poster"} <= set(printed)

  def test_omits_the_bokslutsdispositioner_section_when_no_dispositions_are_booked(self) -> None:
    assert not {"Bokslutsdispositioner", "Summa bokslutsdispositioner"} & set(labels(income()))

  def test_ties_arets_resultat_to_the_mapping_total_and_the_booked_2099(self) -> None:
    last = income()[-1]
    assert (last["label"], last.get("semantic_key"), last.get("is_total")) == ("Årets resultat", "income_statement_result", True)
    assert last["current"] == map_trial_balances_to_k2(CURRENT, None).totals.arets_resultat.current == 300_000

  def test_fills_the_jamforelsear_column_when_a_previous_year_exists_none_otherwise(self) -> None:
    with_previous = income(PREVIOUS)
    assert labelled(with_previous, "Nettoomsättning")["previous"] == 250_000
    assert labelled(with_previous, "Årets resultat")["previous"] == 150_000
    assert labelled(income(), "Nettoomsättning")["previous"] is None


class TestBuildBrRows:
  def test_renders_a_debit_on_account_2650_under_receivables_instead_of_liabilities(self) -> None:
    sheet = balance(current=REPORTED_ACCOUNTS)
    assert labelled(sheet.assets, "Övriga fordringar")["current"] == 25
    assert labelled(sheet.equity_liabilities, "Övriga skulder")["current"] == 0
    assert sheet.assets[-1]["current"] == sheet.equity_liabilities[-1]["current"] == 140

  def test_renders_kassa_och_bank_as_a_post_and_ends_both_sides_on_tied_totals(self) -> None:
    sheet = balance()
    (result,) = keyed(sheet.equity_liabilities, "balance_sheet_current_year_result")
    assert (result["label"], result["current"]) == ("Årets resultat", 300_000)
    assert labelled(sheet.assets, "Kassa och bank")["current"] == 600_000
    assert (sheet.assets[-1]["label"], sheet.assets[-1]["current"]) == ("Summa tillgångar", 600_000)
    assert (sheet.equity_liabilities[-1]["label"], sheet.equity_liabilities[-1]["current"]) == ("Summa eget kapital och skulder", 600_000)

  def test_omits_zero_subsections(self) -> None:
    sheet = balance()
    assert not {"Varulager m.m.", "Obeskattade reserver", "Långfristiga skulder"} & set(labels([*sheet.assets, *sheet.equity_liabilities]))

  def test_keeps_statutory_always_visible_posts_even_at_zero(self) -> None:
    sheet = balance()
    assert "Övriga fordringar" in labels(sheet.assets)
    assert {"Leverantörsskulder", "Balanserat resultat"} <= set(labels(sheet.equity_liabilities))

  def test_maps_equity_to_bundet_and_fritt_posts_with_previous_year_figures(self) -> None:
    rows = balance(PREVIOUS).equity_liabilities
    figures = {label: (labelled(rows, label)["current"], labelled(rows, label)["previous"]) for label in ("Aktiekapital", "Balanserat resultat")}
    assert figures == {"Aktiekapital": (50_000, 50_000), "Balanserat resultat": (250_000, 100_000)}
    assert (labelled(rows, "Summa eget kapital")["current"], labelled(rows, "Summa eget kapital")["previous"]) == (600_000, 300_000)

  def test_keys_the_registered_aktiekapital_and_the_equity_total_for_the_kontrollbalans_check(self) -> None:
    # completeness.py compares them (ABL 25 kap. 13 §) without reading labels.
    rows = balance().equity_liabilities
    (capital,), (total,) = keyed(rows, "balance_sheet_share_capital"), keyed(rows, "balance_sheet_equity_total")
    assert (capital["label"], capital["current"]) == ("Aktiekapital", 50_000)
    assert (total["label"], total["current"], total.get("is_total")) == ("Summa eget kapital", 600_000, True)

  def test_produces_no_mapper_warnings_for_the_balanced_fixture(self) -> None:
    assert not map_trial_balances_to_k2(CURRENT, PREVIOUS).warnings

  def test_prints_the_same_jamforelsear_column_whether_or_not_that_year_was_closed_in_the_books(self) -> None:
    # The comparison year with its result still on the result accounts and nothing on 2099 (Accounted's crm#1080).
    derived = balance(TrialBalancePair(PREVIOUS.pre_closing, PREVIOUS.pre_closing))
    assert derived == balance(PREVIOUS)
    assert [row["previous"] for row in keyed(derived.equity_liabilities, "balance_sheet_current_year_result")] == [150_000]
    assert [row["previous"] for row in keyed(derived.equity_liabilities, "balance_sheet_equity_total")] == [300_000]
    assert derived.assets[-1]["previous"] == derived.equity_liabilities[-1]["previous"] == 300_000


def every_post() -> TrialBalancePair:
  """A year with every post of the mapper non-zero, and K3's own accounts."""

  def rows(mappings: Any, start: int) -> list[Any]:
    return [tb_row(mapping.ranges[0].start, mapping.ranges[0].start, **{mapping.balance: start + index * 10}) for index, mapping in enumerate(mappings)]

  own = {"1010": 500, "1370": 600, "1640": 700, "2089": -800, "2096": -900, "2240": -950, "2250": -970}
  k3_accounts = [tb_row(account, account, debit=max(amount, 0), credit=max(-amount, 0)) for account, amount in own.items()]
  return TrialBalancePair([*rows(K2_BR_MAPPINGS, 1_000), *k3_accounts], rows(K2_RR_MAPPINGS, 2_000))


def filed_rows(nodes: Sequence[StatementNode], amounts: ConceptAmounts, totals: StatementTotals) -> list[Any]:
  """What the iXBRL document prints: each row's label and its amount, in order. renderStatementRows itself is closing.api.13; both
  documents print what printed_rows gives."""
  return [
    (node.label, None if isinstance(node, HeadingNode) or amount is None else (-1 if node.display_minus else 1) * amount.current)
    for node, amount in printed_rows(nodes, amounts, totals)
  ]


def printed(rows: Sequence[StatementRow]) -> list[Any]:
  return [(row["label"], row["current"]) for row in rows]


class TestOneRowListForThePdfAndTheFiling:
  def test_k2_the_same_posts_labels_order_and_amounts(self) -> None:
    year = every_post()
    k2 = map_trial_balances_to_k2(year, year)
    sheet = build_br_rows(k2)
    assert printed(build_rr_rows(k2)) == filed_rows(K2_RESULTATRAKNING, k2.rr, k2.totals)
    assert printed(sheet.assets) == filed_rows(K2_BALANSRAKNING_TILLGANGAR, k2.br, k2.totals)
    assert printed(sheet.equity_liabilities) == filed_rows(K2_BALANSRAKNING_EGET_KAPITAL_SKULDER, k2.br, k2.totals)

  def test_k3_the_same_posts_labels_order_and_amounts_the_taxonomys_own(self) -> None:
    year = every_post()
    k3 = to_k3_presentation(map_trial_balances_to_k2(year, year), year.full, year.full)
    rr, br = k3_concept_amounts(k3.rr, k3.br)
    sheet = build_br_rows(k3)
    assert printed(build_rr_rows(k3)) == filed_rows(K3_RESULTATRAKNING, rr, k3.totals)
    assert printed(sheet.assets) == filed_rows(K3_BALANSRAKNING_TILLGANGAR, br, k3.totals)
    assert printed(sheet.equity_liabilities) == filed_rows(K3_BALANSRAKNING_EGET_KAPITAL_SKULDER, br, k3.totals)

  def test_hides_what_the_filing_hides(self) -> None:
    # A post with nothing in either year, a group whose total is zero.
    k2 = map_trial_balances_to_k2(CURRENT, None)
    rows = build_br_rows(k2).assets
    assert printed(rows) == filed_rows(K2_BALANSRAKNING_TILLGANGAR, k2.br, k2.totals)
    assert "Varulager m.m." not in labels(rows)
