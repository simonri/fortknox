"""Port of src/lib/bookkeeping/__tests__/proposal-preview.test.ts: the proposal preview shows the verifikat the booking
posts.

The cases of the browser's former copy of the mapping builders, asserted on the engine path in the shape the review shows
(sides, amounts, the money leg flagged), and the preview checked against the categorize dry run line for line. The dry run
and the bank-row mapping are banking's (needs_stub); the preview's own steps around them run here over a stand-in mapping.
Against Node, a typed total over the whole catalog is tests/parity/bookkeeping/test_parity_bookkeeping_api15.py's.
"""

from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping.booking_templates import build_mapping_result_from_template, get_template_by_id
from api.bookkeeping.category_mapping import build_mapping_result_from_category
from api.bookkeeping.counterparty_templates import build_mapping_result_from_counterparty_template
from api.bookkeeping.proposal_preview import preview_proposal_lines, to_proposal_lines
from api.bookkeeping.rc_basis_reconcile import reconcile_rc_basis_with_cost_lines
from api.bookkeeping.service import CounterpartyTemplateMatch
from api.bookkeeping.transaction_entries import build_transaction_entry_lines
from api.bookkeeping.vat_entries import chart_vat_treatments_of
from api.money import sum_ore
from api.tests.bookkeeping.booking_template_fakes import fake_currency_owner_stubs, fake_vat_treatment_stubs
from api.tests.bookkeeping.proposal_preview_fakes import fake_categorize_context
from api.tests.fixtures.accounted_rows import make_categorization_template, make_transaction
from api.tests.fixtures.pg import Seeded, insert_transaction, seed_company
from api.tests.ledger.conftest import insert_account
from api.transactions import categorize_core
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

LOG = structlog.get_logger()
DRY_RUN = "api.transactions.categorize_core.categorize_transaction"
MAPPING = "api.transactions.categorize_core.build_categorize_mapping"

type Row = tuple[str, str, str | int] | tuple[str, str, str | int, str]


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_currency_owner_stubs(monkeypatch)
  fake_vat_treatment_stubs(monkeypatch)
  fake_categorize_context(monkeypatch)


def chart_of(codes: Mapping[str, str | tuple[str, float]] | None = None) -> dict[str, dict[str, Any]]:
  """The company's momskoder: account -> momskod, or (momskod, momssats)."""
  return chart_vat_treatments_of(
    [
      {
        "account_number": account,
        "default_vat_treatment": code[0] if isinstance(code, tuple) else code,
        "default_vat_rate": code[1] if isinstance(code, tuple) else None,
      }
      for account, code in (codes or {}).items()
    ]
  )


def sek(amount: str | int, **over: Any) -> dict[str, Any]:
  value = Decimal(amount)
  return make_transaction(**{"amount": value, "amount_sek": value, "currency": "SEK", "exchange_rate": 1, **over})


def shown(tx: Mapping[str, Any], mapping: Mapping[str, Any], chart: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
  """The lines the review shows for a mapping: the booking's own assembly, the basis settled with the chart."""
  return to_proposal_lines(tx, build_transaction_entry_lines(tx, reconcile_rc_basis_with_cost_lines(mapping, chart or {})))


def shape(lines: Iterable[Mapping[str, Any]]) -> list[tuple[str, str, Decimal, bool]]:
  return sorted((line["side"], line["account"], line["amount"], line.get("settlement", False)) for line in lines)


def rows(*expected: Row) -> list[tuple[str, str, Decimal, bool]]:
  return sorted((row[0], row[1], Decimal(row[2]), len(row) == 4) for row in expected)


def total(lines: Iterable[Mapping[str, Any]], side: str) -> Decimal:
  return sum_ore(line["amount"] for line in lines if line["side"] == side)


def assert_balanced(lines: Sequence[Mapping[str, Any]], label: str = "") -> None:
  assert total(lines, "debet") == total(lines, "kredit"), label


def line_of(side: str, account: str, amount: str | int, *, settlement: bool = False) -> dict[str, Any]:
  return {"side": side, "account": account, "amount": Decimal(amount), **({"settlement": True} if settlement else {})}


def accounts(lines: Iterable[Mapping[str, Any]]) -> list[str]:
  return sorted(line["account"] for line in lines)


def settlement_of(lines: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
  [line] = [dict(line) for line in lines if line.get("settlement")]
  return line


def category(name: str, tx: Mapping[str, Any], entity_type: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
  return dict(build_mapping_result_from_category(name, tx, name != "private", entity_type, *args, **kwargs))


def pair(debit_account: str, credit_account: str, **over: Any) -> dict[str, Any]:
  """A catalog-shaped template of one pair, for the template builder."""
  base = dict(get_template_by_id("it_saas_eu") or {})
  for key in ("debit_account_ab", "credit_account_ab"):
    base.pop(key, None)
  neutral = {"id": "pair", "direction": "expense", "entity_applicability": "all", "vat_treatment": None, "vat_rate": Decimal(0)}
  return {**base, **neutral, "deductibility": "full", "default_private": False, "debit_account": debit_account, "credit_account": credit_account, **over}


def template(tx: Mapping[str, Any], entry: Any, entity_type: Any = "enskild_firma") -> Any:
  return build_mapping_result_from_template(entry, tx, entity_type)


def learned(tx: Mapping[str, Any], entity_type: Any = "enskild_firma", **over: Any) -> dict[str, Any]:
  match = CounterpartyTemplateMatch(template=make_categorization_template(**over), match_method="exact_alias", confidence=0.9)
  return dict(build_mapping_result_from_counterparty_template(match, tx, entity_type))


class TestTheMoneyLegTheBookingPosts:
  @pytest.mark.parametrize("name", ["income_services", "income_products", "income_other", "expense_software", "expense_bank_fees", "private"])
  def test_flags_exactly_the_bank_leg_on_the_side_the_money_moved_balanced(self, name: str) -> None:
    for treatment in (None, "standard_25", "reduced_12", "reduced_6", "exempt", "export", "reverse_charge"):
      for amount in ("-125", "125", "-102.06", "102.06", "-0.07", "0.07"):
        tx = sek(amount)
        lines = shown(tx, category(name, tx, "enskild_firma", treatment))
        expected = line_of("kredit" if tx["amount"] < 0 else "debet", "1930", str(abs(tx["amount"])), settlement=True)
        assert settlement_of(lines) == expected, (treatment, amount)
        assert_balanced(lines, f"{treatment} {amount}")


class TestCategoryBookings:
  def test_books_an_expense_with_its_moms_out_of_the_gross_the_bank_leg_the_settlement(self) -> None:
    tx = sek("-123.45")
    assert shape(shown(tx, category("expense_software", tx, "enskild_firma", "standard_25"))) == rows(
      ("debet", "5420", "98.76"), ("debet", "2641", "24.69"), ("kredit", "1930", "123.45", "s")
    )

  def test_books_income_with_utgaende_moms_and_the_bank_debited(self) -> None:
    tx = sek(106)
    assert shape(shown(tx, category("income_services", tx, "enskild_firma", "reduced_6"))) == rows(
      ("debet", "1930", 106, "s"), ("kredit", "2631", 6), ("kredit", "3003", 100)
    )

  def test_books_a_foreign_row_in_kronor(self) -> None:
    tx = make_transaction(amount=-100, currency="EUR", amount_sek=-1150, exchange_rate=Decimal("11.5"))
    lines = shown(tx, category("expense_other", tx, "enskild_firma", "standard_25"))
    assert settlement_of(lines) == line_of("kredit", "1930", 1150, settlement=True)
    assert total(lines, "debet") == 1150

  def test_books_the_whole_reverse_charge_set_the_basis_pair_on_the_chosen_kind(self) -> None:
    tx = sek(-1000)
    assert shape(shown(tx, category("expense_software", tx, "aktiebolag", "reverse_charge"))) == rows(
      ("debet", "5420", 1000), ("kredit", "1930", 1000, "s"), ("debet", "2645", 250), ("kredit", "2614", 250), ("debet", "4535", 1000), ("kredit", "4598", 1000)
    )  # fmt: skip
    non_eu = shown(tx, category("expense_software", tx, "enskild_firma", "reverse_charge", reverse_charge_kind="non_eu_services"))
    assert line_of("debet", "4531", 1000) in non_eu

  def test_balances_12_percent_amounts_whose_moms_is_an_exact_half_ore_net_by_subtraction(self) -> None:
    tx = sek("-102.06")
    assert shape(shown(tx, category("expense_representation", tx, "enskild_firma"))) == rows(
      ("debet", "6072", "91.12"), ("debet", "2641", "10.94"), ("kredit", "1930", "102.06", "s")
    )

  def test_books_a_refund_to_a_customer_with_the_revenue_and_utgaende_moms_debited(self) -> None:
    tx = sek(-125)
    assert shape(shown(tx, category("income_services", tx, "enskild_firma", "standard_25"))) == rows(
      ("debet", "3001", 100), ("debet", "2611", 25), ("kredit", "1930", 125, "s")
    )

  def test_self_assesses_nothing_on_the_refund_of_a_sale_to_an_eu_business(self) -> None:
    tx = sek(-125)
    assert shape(shown(tx, category("income_services", tx, "enskild_firma", "reverse_charge"))) == rows(("debet", "3308", 125), ("kredit", "1930", 125, "s"))


class TestCatalogTemplates:
  def test_books_an_expense_pair_with_its_moms_out_of_the_gross(self) -> None:
    tx = sek(-125)
    entry = pair("6212", "1930", vat_treatment="standard_25", vat_rate=Decimal("0.25"))
    assert shape(shown(tx, template(tx, entry))) == rows(("debet", "6212", 100), ("debet", "2641", 25), ("kredit", "1930", 125, "s"))

  def test_books_income_with_the_rate_mapped_utgaende_moms_account(self) -> None:
    tx = sek(112)
    entry = pair("1930", "3002", direction="income", vat_treatment="reduced_12", vat_rate=Decimal("0.12"))
    assert shape(shown(tx, template(tx, entry))) == rows(("debet", "1930", 112, "s"), ("kredit", "3002", 100), ("kredit", "2621", 12))

  def test_books_the_full_reverse_charge_verifikat_and_no_basis_pair_on_a_basis_account(self) -> None:
    tx = sek(-1000)

    def reverse_charge(debit_account: str) -> dict[str, Any]:
      return pair(debit_account, "1930", vat_treatment="reverse_charge", reverse_charge_supplier_type="eu_business")

    lines = shown(tx, template(tx, reverse_charge("6540")))
    assert shape(lines) == rows(
      ("debet", "6540", 1000), ("kredit", "1930", 1000, "s"), ("debet", "2645", 250), ("kredit", "2614", 250), ("debet", "4535", 1000), ("kredit", "4598", 1000)
    )  # fmt: skip
    assert_balanced(lines)
    assert accounts(shown(tx, template(tx, reverse_charge("4535")))) == ["1930", "2614", "2645", "4535"]

  def test_rounds_fiktiv_moms_the_way_the_booking_does_on_an_exact_half_figure(self) -> None:
    tx = sek("-8.62")
    lines = shown(tx, template(tx, pair("6540", "1930", vat_treatment="reverse_charge")))
    [input_leg] = [line["amount"] for line in lines if line["account"] == "2645"]
    [output_leg] = [line["amount"] for line in lines if line["account"] == "2614"]
    assert input_leg == output_leg
    assert input_leg in (Decimal("2.15"), Decimal("2.16"))
    assert_balanced(lines)

  def test_balances_12_percent_template_amounts_by_net_by_subtraction(self) -> None:
    tx = sek("-100.94")
    entry = pair("5831", "1930", vat_treatment="reduced_12", vat_rate=Decimal("0.12"))
    assert shape(shown(tx, template(tx, entry))) == rows(("debet", "5831", "90.12"), ("debet", "2641", "10.82"), ("kredit", "1930", "100.94", "s"))


class TestLearnedCounterpartyPairs:
  def test_books_both_reverse_charge_pairs_on_a_purchase_and_mirrors_them_on_a_refund(self) -> None:
    fields = {"debit_account": "6540", "credit_account": "1930", "vat_treatment": "reverse_charge"}
    purchase = sek(-12500)
    assert shape(shown(purchase, learned(purchase, **fields))) == rows(
      ("debet", "6540", 12500), ("kredit", "1930", 12500, "s"), ("debet", "2645", 3125), ("kredit", "2614", 3125),
      ("debet", "4535", 12500), ("kredit", "4598", 12500),
    )  # fmt: skip
    refund = sek(1000)
    assert shape(shown(refund, learned(refund, "aktiebolag", **fields))) == rows(
      ("debet", "1930", 1000, "s"), ("kredit", "6540", 1000), ("kredit", "2645", 250), ("debet", "2614", 250),
      ("kredit", "4535", 1000), ("debet", "4598", 1000),
    )  # fmt: skip

  def test_takes_ingaende_moms_from_the_learned_treatment_on_an_expense_pair_and_mirrors_it_on_a_refund(self) -> None:
    fields = {"debit_account": "6212", "credit_account": "1930", "vat_treatment": "standard_25"}
    out, back = sek(-125), sek(125)
    assert shape(shown(out, learned(out, **fields))) == rows(("debet", "6212", 100), ("debet", "2641", 25), ("kredit", "1930", 125, "s"))
    refund = shown(back, learned(back, **fields))
    assert shape(refund) == rows(("debet", "1930", 125, "s"), ("kredit", "6212", 100), ("kredit", "2641", 25))
    assert_balanced(refund)

  def test_takes_utgaende_moms_from_the_learned_treatment_on_an_income_pair_and_takes_it_back_on_a_refund(self) -> None:
    # crm#1632.
    fields = {"debit_account": "1930", "credit_account": "3001", "vat_treatment": "standard_25", "vat_account": "2611"}
    sale, repayment = sek(1250), sek(-500)
    booked = shown(sale, learned(sale, **fields))
    assert shape(booked) == rows(("debet", "1930", 1250, "s"), ("kredit", "3001", 1000), ("kredit", "2611", 250))
    assert_balanced(booked)
    refunded = shown(repayment, learned(repayment, **fields))
    assert shape(refunded) == rows(("debet", "3001", 400), ("debet", "2611", 100), ("kredit", "1930", 500, "s"))
    assert_balanced(refunded)

  def test_books_an_income_learned_pair_with_no_moms_gross_both_ways(self) -> None:
    fields = {"debit_account": "1930", "credit_account": "3001", "vat_treatment": None, "vat_account": None}
    sale, repayment = sek(1250), sek(-500)
    assert shape(shown(sale, learned(sale, **fields))) == rows(("debet", "1930", 1250, "s"), ("kredit", "3001", 1250))
    assert shape(shown(repayment, learned(repayment, **fields))) == rows(("debet", "3001", 500), ("kredit", "1930", 500, "s"))


def vat_entry(account: str, side: str, **extra: Any) -> dict[str, Any]:
  return {"account": account, "type": "vat", "side": side, "vat_rate": Decimal("0.25"), **extra}


def business(account: str, side: str, ratio: str | int) -> dict[str, Any]:
  return {"account": account, "type": "business", "side": side, "ratio": Decimal(ratio)}


VAT_PATTERN = [vat_entry("2641", "debit"), business("6212", "debit", 1)]
INCOME_PATTERN = [vat_entry("2611", "credit"), business("3001", "credit", 1)]


def by_pattern(tx: Mapping[str, Any], line_pattern: list[dict[str, Any]], debit_account: str = "6212", credit_account: str = "1930") -> list[dict[str, Any]]:
  return shown(tx, learned(tx, debit_account=debit_account, credit_account=credit_account, line_pattern=line_pattern))


class TestLearnedLinePatterns:
  def test_books_the_settlement_the_moms_and_the_business_lines_and_mirrors_them_on_a_refund(self) -> None:
    assert shape(by_pattern(sek(-1000), VAT_PATTERN)) == rows(("kredit", "1930", 1000, "s"), ("debet", "2641", 200), ("debet", "6212", 800))
    refund = by_pattern(sek(1000), VAT_PATTERN)
    assert shape(refund) == rows(("debet", "1930", 1000, "s"), ("kredit", "2641", 200), ("kredit", "6212", 800))
    assert_balanced(refund)
    assert shape(by_pattern(sek(1250), INCOME_PATTERN, "1930", "3001")) == rows(("debet", "1930", 1250, "s"), ("kredit", "2611", 250), ("kredit", "3001", 1000))

  def test_settles_on_the_learned_money_account_2440_on_a_purchase_1510_on_a_sale_swapped_on_a_refund(self) -> None:
    assert settlement_of(by_pattern(sek(-1250), VAT_PATTERN, "4010", "2440")) == line_of("kredit", "2440", 1250, settlement=True)
    assert settlement_of(by_pattern(sek(1250), INCOME_PATTERN, "1510", "3001")) == line_of("debet", "1510", 1250, settlement=True)
    assert settlement_of(by_pattern(sek(1000), VAT_PATTERN, "4010", "2440")) == line_of("debet", "2440", 1000, settlement=True)

  def test_books_the_ore_difference_on_3740_beside_or_opposite_the_business_side_mirrored_on_a_refund(self) -> None:
    def thirds(ratio: str) -> list[dict[str, Any]]:
      return [business(account, "debit", ratio) for account in ("6110", "6212", "6991")]

    # #1898
    assert line_of("debet", "3740", "0.1") in by_pattern(sek(-100), thirds("0.333"))
    over = by_pattern(sek(-100), thirds("0.3334"))
    assert line_of("kredit", "3740", "0.02") in over
    assert total(over, "debet") == Decimal("100.02")
    mirrored = by_pattern(sek(100), thirds("0.3334"))
    assert line_of("kredit", "6110", "33.34") in mirrored
    assert line_of("debet", "3740", "0.02") in mirrored
    assert_balanced(mirrored)

  def test_balances_a_50_50_pattern_on_every_amount_0_01_to_50_00_kr(self) -> None:
    half = [business("6110", "debit", "0.5"), business("6212", "debit", "0.5")]
    lines = by_pattern(sek("-100.03"), half, "6110")
    assert line_of("debet", "6110", "50.02") in lines
    assert line_of("kredit", "3740", "0.01") in lines
    for ore in range(1, 5001):
      tx = {
        "id": "t",
        "date": "2026-06-01",
        "description": "",
        "currency": "SEK",
        "exchange_rate": 1,
        "amount": -Decimal(ore) / 100,
        "amount_sek": -Decimal(ore) / 100,
      }
      assert_balanced(by_pattern(tx, half, "6110"), str(ore))

  def test_books_a_learned_reverse_charge_basis_pair_balanced_and_ignores_a_stray_ratio_on_a_moms_entry(self) -> None:
    basis = [business("4531", "debit", "0.3334"), business("4598", "credit", "0.3333"), business("5420", "debit", "0.3333")]
    for amount in ("-250", "-0.01", "-99.99", "-1234.56", "250", "0.03"):
      assert_balanced(by_pattern(sek(amount), basis, "5420"), amount)
    assert shape(by_pattern(sek(-250), basis, "5420")) == rows(
      ("kredit", "1930", 250, "s"), ("debet", "5420", 250), ("debet", "2645", "62.5"), ("kredit", "2614", "62.5"), ("debet", "4531", 250),
      ("kredit", "4598", 250),
    )  # fmt: skip
    stray = [vat_entry("2641", "debit", ratio=Decimal("0.5")), business("6212", "debit", 1)]
    assert accounts(by_pattern(sek(-1000), stray)) == ["1930", "2641", "6212"]


class TestCompanyMomskoder:
  """crm#1096: a cost account the company gave a reverse-charge momskod reports ruta 20-24 itself, at its momssats; the
  booking settles the set with the chart."""

  def test_books_no_basis_pair_on_an_account_that_reports_it_at_the_accounts_momssats(self) -> None:
    tx = sek(-1000)
    booked = category("expense_software", tx, "enskild_firma", "reverse_charge")
    assert "4598" not in accounts(shown(tx, {**booked, "debit_account": "6540"}, chart_of({"6540": "reverse_charge_eu_services"})))
    at_twelve = shown(tx, {**booked, "debit_account": "4057"}, chart_of({"4057": ("reverse_charge_eu_goods", 0.12)}))
    assert shape(at_twelve) == rows(("kredit", "1930", 1000, "s"), ("kredit", "2624", 120), ("debet", "2645", 120), ("debet", "4057", 1000))

  def test_settles_a_catalog_template_and_a_learned_pair_with_the_chart_and_keeps_the_pair_without_it(self) -> None:
    tx = sek(-1000)
    saas = template(tx, get_template_by_id("it_saas_eu"))
    assert accounts(shown(tx, saas, chart_of({"5420": "reverse_charge_eu_services"}))) == ["1930", "2614", "2645", "5420"]
    assert "4598" in accounts(shown(tx, saas))
    for amount in (-1000, 1000):
      row = sek(amount)
      goods = learned(row, "aktiebolag", debit_account="4056", credit_account="1930", vat_treatment="reverse_charge")
      assert "4535" not in accounts(shown(row, goods, chart_of({"4056": "reverse_charge_eu_goods"})))

  def test_shrinks_a_learned_patterns_pair_by_the_cost_lines_that_report_the_basis_re_rating_them(self) -> None:
    pattern = [business("4531", "debit", "0.5"), business("4598", "credit", "0.5"), business("5420", "debit", "0.25"), business("6540", "debit", "0.25")]
    tx = sek(-1000)
    mapping = learned(tx, "aktiebolag", debit_account="5420", credit_account="1930", vat_treatment=None, line_pattern=pattern)
    shrunk = shown(tx, mapping, chart_of({"6540": "reverse_charge_non_eu_services"}))
    assert [line["amount"] for line in shrunk if line["account"] == "4531"] == [500]
    at_six = shown(tx, mapping, chart_of({"6540": ("reverse_charge_non_eu_services", 0.06)}))
    assert [line["amount"] for line in at_six if line["account"] == "2634"] == [30]
    assert_balanced(at_six)


# ── preview_proposal_lines against the booking ───────────────────────────────────────────────────────────────


async def settings(session: AsyncSession, s: Seeded, entity_type: str = "aktiebolag", skattekonto: str | None = None) -> None:
  await session.execute(text("UPDATE companies SET entity_type = :e WHERE id = :c"), {"e": entity_type, "c": s.company_id})
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, user_id, entity_type, vat_registered, skattekonto_account) VALUES (:c, :u, :e, true, :k)
      ON CONFLICT (company_id) DO UPDATE SET entity_type = EXCLUDED.entity_type, vat_registered = true, skattekonto_account = EXCLUDED.skattekonto_account
    """),
    {"c": s.company_id, "u": s.user_id, "e": entity_type, "k": skattekonto},
  )


@pytest_asyncio.fixture
async def s(session: AsyncSession) -> Seeded:
  seeded = await seed_company(session)
  await settings(session, seeded)
  return seeded


async def preview_of(session: AsyncSession, s: Seeded, tx_id: UUID, booking: dict[str, Any]) -> dict[str, Any]:
  return await preview_proposal_lines(session, s.company_id, LOG, {"transaction_id": str(tx_id), "booking": booking})


async def dry_run_of(session: AsyncSession, s: Seeded, tx_id: UUID, booking: dict[str, Any]) -> dict[str, Any]:
  return await categorize_core.categorize_transaction(session, s.user_id, s.company_id, str(tx_id), booking, on_booked="refuse", dry_run=True)


async def bank_row(session: AsyncSession, s: Seeded, amount: int = -1250) -> UUID:
  return await insert_transaction(session, s.company_id, s.user_id, amount=amount, description="KONTORSBOLAGET")


@pytest.mark.asyncio
class TestPreviewForABankRow:
  """The categorize dry run, line for line."""

  @pytest.mark.needs_stub(DRY_RUN)
  @pytest.mark.parametrize(
    ("booking", "active"),
    [
      ({"is_business": True, "category": "expense_software", "vat_treatment": "standard_25"}, None),
      ({"is_business": True, "category": "expense_software", "template_id": "it_saas_eu"}, None),
      ({"is_business": True, "category": "expense_representation", "vat_treatment": "reduced_12", "vat_amount": 120}, None),
      ({"is_business": True, "category": "expense_other", "account_override": "6540", "vat_treatment": "standard_25"}, "6540"),
      ({"is_business": False}, None),
    ],
    ids=["a-category-with-its-moms", "a-catalog-template", "the-underlags-moms-over-the-rate", "an-account-the-person-picked", "a-private-marking"],
  )
  async def test_shows_the_dry_run(self, session: AsyncSession, s: Seeded, booking: dict[str, Any], active: str | None) -> None:
    if active:
      await insert_account(session, s.company_id, s.user_id, active)
    tx_id = await bank_row(session, s)
    preview = await preview_of(session, s, tx_id, booking)
    assert preview["ok"] is True
    assert len(preview["lines"]) >= 2
    assert settlement_of(preview["lines"])
    dry_run = await dry_run_of(session, s, tx_id, booking)
    assert dry_run["ok"] is True
    assert preview["lines"] == to_proposal_lines(dry_run["preview"]["transaction"], dry_run["preview"]["lines"])
    assert_balanced(preview["lines"])

  @pytest.mark.needs_stub(MAPPING)
  async def test_books_the_underlags_moms_instead_of_the_rates_the_net_absorbing_the_difference(self, session: AsyncSession, s: Seeded) -> None:
    booking = {"is_business": True, "category": "expense_representation", "vat_treatment": "reduced_12", "vat_amount": Decimal("73.17")}
    preview = await preview_of(session, s, await bank_row(session, s, -546), booking)
    assert line_of("debet", "2641", "73.17") in preview["lines"]
    assert line_of("kredit", "1930", 546, settlement=True) in preview["lines"]
    assert [line["amount"] for line in preview["lines"] if line["side"] == "debet" and line["account"] != "2641"] == [Decimal("472.83")]

  @pytest.mark.needs_stub(DRY_RUN)
  async def test_places_an_account_the_chart_has_inactive_the_booking_refuses_it_until_the_review_activates_it(self, session: AsyncSession, s: Seeded) -> None:
    await insert_account(session, s.company_id, s.user_id, "6541", is_active=False)
    booking = {"is_business": True, "category": "expense_other", "account_override": "6541", "vat_treatment": "standard_25"}
    tx_id = await bank_row(session, s)
    preview = await preview_of(session, s, tx_id, booking)
    assert [line["account"] for line in preview["lines"] if line["side"] == "debet" and not line["account"].startswith("26")] == ["6541"]
    dry_run = await dry_run_of(session, s, tx_id, booking)
    assert (dry_run["ok"], dry_run["code"]) == (False, "TX_CATEGORIZE_INVALID_ACCOUNT")

  @pytest.mark.needs_stub(MAPPING)
  async def test_places_an_account_the_chart_lacks_dropping_moms_on_a_balance_sheet_account_as_the_booking_does(self, session: AsyncSession, s: Seeded) -> None:
    booking = {"is_business": True, "category": "expense_other", "account_override": "2893", "vat_treatment": "standard_25"}
    preview = await preview_of(session, s, await bank_row(session, s), booking)
    assert shape(preview["lines"]) == rows(("debet", "2893", 1250), ("kredit", "1930", 1250, "s"))

  async def test_answers_an_unknown_row_and_another_companys_as_not_found(self, session: AsyncSession, s: Seeded) -> None:
    booking = {"is_business": True, "category": "expense_other"}
    not_found = {"ok": False, "code": "TX_CATEGORIZE_TX_NOT_FOUND"}
    assert await preview_of(session, s, uuid4(), booking) == not_found
    other = await seed_company(session)
    assert await preview_of(session, s, await bank_row(session, other), booking) == not_found

  @pytest.mark.needs_stub(MAPPING)
  async def test_answers_the_bookings_refusals_an_underlag_moms_above_the_maximum_a_foreign_row_without_kronor(self, session: AsyncSession, s: Seeded) -> None:
    tx_id = await bank_row(session, s)
    too_much = {"is_business": True, "category": "expense_representation", "vat_treatment": "reduced_12", "vat_amount": 600}
    assert (await preview_of(session, s, tx_id, too_much))["code"] == "TX_CATEGORIZE_INVALID_VAT_AMOUNT"
    await session.execute(text("UPDATE transactions SET currency = 'EUR', amount_sek = NULL, exchange_rate = NULL WHERE id = :t"), {"t": tx_id})
    assert (await preview_of(session, s, tx_id, {"is_business": True, "category": "expense_other"}))["code"] == "TX_MISSING_SEK_VALUE"


@pytest.mark.asyncio
class TestPreviewAroundTheBookingsMapping:
  """The preview's own steps with banking's mapping standing in: the category builder on the row as read, or a refusal."""

  BOOKING: dict[str, Any] = {"is_business": True, "category": "expense_software", "vat_treatment": "standard_25"}

  @staticmethod
  def mapping(monkeypatch: pytest.MonkeyPatch, answer: Any = None) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def build_categorize_mapping(_session: Any, _company_id: Any, transaction: Any, booking: Any, context: Any, **options: Any) -> dict[str, Any]:
      calls.append({"booking": booking, "context": context, **options})
      if answer is not None:
        return answer
      return {"ok": True, "mappingResult": category(booking["category"], transaction, context["entityType"], booking["vat_treatment"])}

    monkeypatch.setattr(categorize_core, "build_categorize_mapping", build_categorize_mapping)
    return calls

  async def test_shows_the_lines_of_the_mapping_asked_for_as_a_preview(self, session: AsyncSession, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = self.mapping(monkeypatch)
    preview = await preview_of(session, s, await bank_row(session, s), self.BOOKING)
    assert preview["ok"] is True
    assert shape(preview["lines"]) == rows(("debet", "5420", 1000), ("debet", "2641", 250), ("kredit", "1930", 1250, "s"))
    [call] = calls
    assert (call["booking"], call["log"], call["preview"], call["context"]["entityType"]) == (self.BOOKING, LOG, True, "aktiebolag")

  async def test_passes_on_the_refusal_of_the_context_and_of_the_mapping(self, session: AsyncSession, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    refusal = {"ok": False, "code": "TX_CATEGORIZE_INVALID_VAT_AMOUNT", "details": {"max": 133.93}}
    calls = self.mapping(monkeypatch, refusal)
    tx_id = await bank_row(session, s)
    unknown = await preview_of(session, s, tx_id, {**self.BOOKING, "template_id": "no_such_template"})
    assert (unknown["ok"], unknown["code"], calls) == (False, "TX_CATEGORIZE_INVALID_TEMPLATE", [])
    assert await preview_of(session, s, tx_id, self.BOOKING) == refusal

  async def test_answers_a_foreign_row_without_kronor_as_the_booking_refuses_it(
    self, session: AsyncSession, s: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    self.mapping(monkeypatch)
    tx_id = await bank_row(session, s)
    await session.execute(text("UPDATE transactions SET currency = 'EUR', amount_sek = NULL, exchange_rate = NULL WHERE id = :t"), {"t": tx_id})
    preview = await preview_of(session, s, tx_id, self.BOOKING)
    assert (preview["ok"], preview["code"], preview["details"]) == (False, "TX_MISSING_SEK_VALUE", {"currency": "EUR", "transaction_date": "2026-06-01"})

  async def test_answers_lines_that_do_not_balance_with_the_bookings_refusal(self, session: AsyncSession, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    stray = {"account_number": "6212", "debit_amount": Decimal(1), "credit_amount": Decimal(0), "description": "", "business_line": True}
    mapping = {**category("expense_software", sek(-1250), "aktiebolag"), "vat_lines": [stray], "all_lines_complete": True}
    self.mapping(monkeypatch, {"ok": True, "mappingResult": mapping})
    asked: list[Any] = []

    def lines_not_balanced_refusal(err: Any, transaction: Any, booking: Any) -> dict[str, Any]:
      asked.append((err.code, str(transaction["id"]), booking))
      return {"ok": False, "code": err.code}

    monkeypatch.setattr(categorize_core, "lines_not_balanced_refusal", lines_not_balanced_refusal)
    tx_id = await bank_row(session, s)
    assert await preview_of(session, s, tx_id, self.BOOKING) == {"ok": False, "code": "TX_LINES_NOT_BALANCED"}
    assert asked == [("TX_LINES_NOT_BALANCED", str(tx_id), self.BOOKING)]


@pytest.mark.asyncio
class TestPreviewForATypedTotal:
  @staticmethod
  async def total_of(session: AsyncSession, s: Seeded, **request: Any) -> dict[str, Any]:
    return await preview_proposal_lines(session, s.company_id, LOG, request)

  async def test_books_an_expense_template_with_its_moms_an_income_template_as_money_in_a_transfer_as_its_two_legs(
    self, session: AsyncSession, s: Seeded
  ) -> None:
    travel = await self.total_of(session, s, amount=376, template_id="travel_transport")
    assert shape(travel["lines"]) == rows(("debet", "5810", "354.72"), ("debet", "2641", "21.28"), ("kredit", "1930", 376, "s"))
    sale = await self.total_of(session, s, amount=1250, template_id="revenue_standard_25")
    assert shape(sale["lines"]) == rows(("debet", "1930", 1250, "s"), ("kredit", "3001", 1000), ("kredit", "2611", 250))
    transfer = await self.total_of(session, s, amount=5000, template_id="financial_tax_account")
    assert shape(transfer["lines"]) == rows(("debet", "1630", 5000), ("kredit", "1930", 5000, "s"))

  async def test_books_the_skattekonto_deposit_on_2012_for_an_enskild_firma_that_runs_its_skattekonto_there(self, session: AsyncSession, s: Seeded) -> None:
    # PH 175.
    await settings(session, s, "enskild_firma", "2012")
    transfer = await self.total_of(session, s, amount=5000, template_id="financial_tax_account")
    assert shape(transfer["lines"]) == rows(("debet", "2012", 5000), ("kredit", "1930", 5000, "s"))

  async def test_settles_a_reverse_charge_template_with_the_companys_momskoder(self, session: AsyncSession, s: Seeded) -> None:
    await insert_account(session, s.company_id, s.user_id, "6540", default_vat_treatment="reverse_charge_non_eu_services")
    services = await self.total_of(session, s, amount=2000, template_id="it_services_foreign")
    assert accounts(services["lines"]) == ["1930", "2614", "2645", "6540"]

  async def test_books_an_utlagg_pair_under_omvand_skattskyldighet_the_basis_on_the_suppliers_kind_against_the_claims_liability(
    self, session: AsyncSession, s: Seeded
  ) -> None:
    claim = {"debit_account": "5420", "credit_account": "2820", "vat_treatment": "reverse_charge", "reverse_charge_supplier_type": "non_eu_business"}
    lines = await self.total_of(session, s, amount=1000, pair=claim)
    assert shape(lines["lines"]) == rows(
      ("debet", "5420", 1000), ("kredit", "2820", 1000, "s"), ("debet", "2645", 250), ("kredit", "2614", 250), ("debet", "4531", 1000), ("kredit", "4598", 1000)
    )  # fmt: skip

  async def test_refuses_a_template_the_catalog_does_not_have(self, session: AsyncSession, s: Seeded) -> None:
    refusal = await self.total_of(session, s, amount=100, template_id="no_such_template")
    assert (refusal["ok"], refusal["code"]) == (False, "TX_CATEGORIZE_INVALID_TEMPLATE")

  async def test_writes_nothing(self, session: AsyncSession, s: Seeded) -> None:
    await self.total_of(session, s, amount=376, template_id="travel_transport")
    assert not (session.new or session.dirty)
    assert await session.scalar(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": s.company_id}) == 0
