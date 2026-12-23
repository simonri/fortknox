"""Port of src/lib/bookkeeping/__tests__/counterparty-template-income-vat.test.ts (28 cases).

A learned single pair books the moms its learned booking carried (crm#1632). A pair learned from Swish sales
(D 1930 / K 3001 / K 2611, stored as vat_treatment standard_25, vat_account 2611) used to book every later sale gross
on 3001 with no utgående moms: the replay wrote a moms line only for money out, always on 2641.

The subjects are counterparty-templates.ts (bookkeeping.delta.19) and vat-entries.ts (bookkeeping.delta.23) at
f55bc8614: the head-only names (output_vat_treatment_of_account, vat_account_nature) are read off the module by name,
and every case the port at the previous pin does not answer yet is a strict xfail until its chunk closes (the two
vat-entries.ts names were ported early by bookkeeping.delta.19). Where the TS
captured the insert in a supabase mock, the learned template is the real categorization_templates row.
"""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping import vat_entries
from api.bookkeeping.category_mapping import build_mapping_result_from_category
from api.bookkeeping.counterparty_templates import CounterpartyTemplateMatch, build_mapping_result_from_counterparty_template, upsert_counterparty_template
from api.bookkeeping.transaction_entries import build_transaction_entry_lines
from api.money import round_ore
from api.tests.bookkeeping.counterparty_db import template_rows
from api.tests.bookkeeping.counterparty_fakes import fake_counterparty_owner_stubs
from api.tests.fixtures.accounted_rows import make_categorization_template, make_transaction
from api.tests.fixtures.pg import seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy.ext.asyncio import AsyncSession

TEMPLATES_HEAD = behind_pin("files", "src/lib/bookkeeping/counterparty-templates.ts", "a learned pair books its learned moms side (bookkeeping.delta.19)")


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_counterparty_owner_stubs(monkeypatch)


def vat_head(name: str) -> Any:
  """A name vat_entries has only at f55bc8614."""
  return getattr(vat_entries, name)


def sek(amount: float, **over: Any) -> dict[str, Any]:
  return make_transaction(**{"amount": amount, "amount_sek": amount, "currency": "SEK", "exchange_rate": 1, **over})


def book(over: dict[str, Any], tx: dict[str, Any], vat_registered: bool | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
  match = CounterpartyTemplateMatch(template=make_categorization_template(**over), match_method="exact_alias", confidence=0.9)
  result = dict(build_mapping_result_from_counterparty_template(match, tx, "aktiebolag", vat_registered))
  return result, build_transaction_entry_lines(tx, result)


def legs(lines: list[dict[str, Any]]) -> dict[str, tuple[Decimal, Decimal]]:
  """Each account's (debit, credit), one line per account in these entries."""
  return {line["account_number"]: (Decimal(str(line["debit_amount"])), Decimal(str(line["credit_amount"]))) for line in lines}


def as_legs(expected: dict[str, tuple[float, float]]) -> dict[str, tuple[Decimal, Decimal]]:
  return {account: (Decimal(str(d)), Decimal(str(c))) for account, (d, c) in expected.items()}


def expect_balanced(lines: list[dict[str, Any]]) -> None:
  debits = round_ore(sum((Decimal(str(line["debit_amount"])) for line in lines), Decimal(0)))
  credit_sum = round_ore(sum((Decimal(str(line["credit_amount"])) for line in lines), Decimal(0)))
  assert debits == credit_sum
  assert debits > 0


def sale_pair(**over: Any) -> dict[str, Any]:
  return {
    "counterparty_name": "swish inbetal",
    "counterparty_aliases": ["swish inbetal"],
    "debit_account": "1930",
    "credit_account": "3001",
    "category": "income_services",
    **over,
  }


class TestTheMomsSideOfAnAccount:
  # outputVatTreatmentOfAccount and vatAccountNature were ported early by bookkeeping.delta.19.
  @pytest.mark.parametrize(
    ("account", "treatment", "nature"),
    [
      ("2611", "standard_25", "income"),
      ("2621", "reduced_12", "income"),
      ("2631", "reduced_6", "income"),
      ("2641", None, "expense"),
      ("2645", None, "expense"),
      ("2614", None, "expense"),
      ("3001", None, None),
    ],
  )
  def test_treatment_and_nature(self, account: str, treatment: str | None, nature: str | None) -> None:
    assert vat_head("output_vat_treatment_of_account")(account) == treatment
    assert vat_head("vat_account_nature")(account) == nature

  def test_has_no_nature_without_an_account(self) -> None:
    assert vat_head("vat_account_nature")(None) is None


class TestAPairLearnedFromSalesBooksUtgaendeMoms:
  @TEMPLATES_HEAD
  @pytest.mark.parametrize(
    ("treatment", "vat_account", "revenue", "gross", "net", "vat"),
    [
      ("standard_25", "2611", "3001", 1250, 1000, 250),
      ("standard_25", "2611", "3001", 99, 79.2, 19.8),
      ("reduced_12", "2621", "3002", 1120, 1000, 120),
      ("reduced_12", "2621", "3002", 100.94, 90.12, 10.82),
      ("reduced_6", "2631", "3003", 1060, 1000, 60),
    ],
  )
  def test_d_1930_gross_k_revenue_net_k_vat_account(self, treatment: str, vat_account: str, revenue: str, gross: float, net: float, vat: float) -> None:
    tx = sek(gross)
    result, lines = book(sale_pair(credit_account=revenue, vat_treatment=treatment, vat_account=vat_account), tx)
    assert result.get("direction_mismatch") is None
    assert legs(lines) == as_legs({"1930": (gross, 0), revenue: (0, net), vat_account: (0, vat)})
    assert len(lines) == 3
    expect_balanced(lines)

  @TEMPLATES_HEAD
  def test_takes_the_moms_side_from_the_learned_direction_when_the_pair_stored_no_moms_account(self) -> None:
    _, lines = book(sale_pair(vat_treatment="standard_25", vat_account=None), sek(1250))
    assert legs(lines) == as_legs({"1930": (1250, 0), "3001": (0, 1000), "2611": (0, 250)})

  def test_still_books_a_pair_learned_with_no_moms_gross(self) -> None:
    result, lines = book(sale_pair(vat_treatment=None, vat_account=None), sek(1250))
    assert result["vat_lines"] == []
    assert legs(lines) == as_legs({"1930": (1250, 0), "3001": (0, 1250)})

  @pytest.mark.parametrize("treatment", ["exempt", "export", "reverse_charge"])
  def test_books_a_sale_learned_without_domestic_moms_gross(self, treatment: str) -> None:
    result, lines = book(sale_pair(credit_account="3305", vat_treatment=treatment, vat_account=None), sek(1250))
    assert result["vat_lines"] == []
    assert legs(lines) == as_legs({"1930": (1250, 0), "3305": (0, 1250)})

  def test_books_the_sale_gross_for_a_company_that_is_not_vat_registered(self) -> None:
    result, lines = book(sale_pair(vat_treatment="standard_25", vat_account="2611"), sek(1250), False)
    assert result["vat_lines"] == []
    assert legs(lines) == as_legs({"1930": (1250, 0), "3001": (0, 1250)})

  @TEMPLATES_HEAD
  def test_takes_the_26x1_back_not_2641_on_a_pair_learned_from_refunds_to_customers(self) -> None:
    # D 3001 / D 2611 / K 1930: learned in the expense direction by its bank side.
    refund_pair = sale_pair(debit_account="3001", credit_account="1930", vat_treatment="standard_25", vat_account="2611")
    result, lines = book(refund_pair, sek(-500))
    assert result.get("direction_mismatch") is None
    assert legs(lines) == as_legs({"3001": (400, 0), "2611": (100, 0), "1930": (0, 500)})
    expect_balanced(lines)

  @TEMPLATES_HEAD
  def test_reduces_ingaende_moms_not_utgaende_on_a_pair_learned_from_a_supplier_refund(self) -> None:
    # D 1930 / K 5410 / K 2641: money in on a purchase account.
    supplier_refund = sale_pair(debit_account="1930", credit_account="5410", vat_treatment="standard_25", vat_account="2641")
    _, lines = book(supplier_refund, sek(1250))
    assert legs(lines) == as_legs({"1930": (1250, 0), "5410": (0, 1000), "2641": (0, 250)})
    expect_balanced(lines)


class TestAPairLearnedFromPurchasesBooksAsBefore:
  @pytest.mark.parametrize(
    ("treatment", "gross", "net", "vat", "label"),
    [
      ("standard_25", 1250, 1000, 250, "Ingående moms 25%"),
      ("reduced_12", 112, 100, 12, "Ingående moms 12%"),
      ("reduced_6", 106, 100, 6, "Ingående moms 6%"),
    ],
  )
  def test_d_6200_net_d_2641_k_1930_gross(self, treatment: str, gross: float, net: float, vat: float, label: str) -> None:
    tx = sek(-gross)
    result, lines = book({"debit_account": "6200", "credit_account": "1930", "vat_treatment": treatment, "vat_account": "2641"}, tx)
    assert [
      {**line, "debit_amount": Decimal(str(line["debit_amount"])), "credit_amount": Decimal(str(line["credit_amount"]))} for line in result["vat_lines"]
    ] == [{"account_number": "2641", "debit_amount": Decimal(str(vat)), "credit_amount": Decimal(0), "description": label}]
    assert legs(lines) == as_legs({"6200": (net, 0), "2641": (vat, 0), "1930": (0, gross)})
    expect_balanced(lines)

  def test_credits_2641_on_a_refund_from_the_supplier_review_gated(self) -> None:
    result, lines = book({"debit_account": "6200", "credit_account": "1930", "vat_treatment": "standard_25", "vat_account": "2641"}, sek(1250))
    assert result["direction_mismatch"] is True
    assert result["requires_review"] is True
    assert legs(lines) == as_legs({"1930": (1250, 0), "6200": (0, 1000), "2641": (0, 250)})


@pytest.mark.asyncio
class TestLearningASaleKeepsItsMomsTreatment:
  @TEMPLATES_HEAD
  @pytest.mark.parametrize(("treatment", "vat_account"), [("standard_25", "2611"), ("reduced_12", "2621"), ("reduced_6", "2631")])
  async def test_a_sale_teaches_its_treatment_and_the_next_sale_replays_it(self, session: AsyncSession, treatment: str, vat_account: str) -> None:
    company = await seed_company(session)
    first = sek(1250, merchant_name="Swish inbetal", description="Swish inbetal", original_description="Swish inbetal")
    sale = build_mapping_result_from_category("income_services", first, True, "aktiebolag", treatment)
    assert [line["account_number"] for line in sale["vat_lines"]] == [vat_account]

    await upsert_counterparty_template(session, company.company_id, first, sale, "user_approved")

    inserted = await template_rows(session, company.company_id)
    assert len(inserted) == 1
    assert (inserted[0]["vat_treatment"], inserted[0]["vat_account"]) == (treatment, vat_account)

    learned = inserted[0]
    _, lines = book(learned, sek(2500, merchant_name="Swish inbetal"))
    vat = next((line for line in lines if line["account_number"] == vat_account), None)
    vat_credit = Decimal(str(vat["credit_amount"])) if vat else Decimal(0)
    assert vat_credit > 0
    revenue = next(line for line in lines if line["account_number"] == learned["credit_account"])
    assert Decimal(str(revenue["credit_amount"])) == round_ore(Decimal(2500) - vat_credit)
    expect_balanced(lines)
