"""The K2 balance sheet sections (src/lib/bokslut/ixbrl/__tests__/k2-br-sections.test.ts): one grouping shared by the årsredovisning (the
totals) and the Balansrapport (k2_br_section_for_account).

The characterization case, a balance in every K2 BR range through both equity tables against the recorded statements, is
test_ixbrl_snapshots.py::test_a_balance_in_every_k2_br_range."""

from collections import Counter
from collections.abc import Sequence
from decimal import Decimal

import pytest
from api.annual_report.ixbrl.k2_mapper import (
  K2_BR_LAYOUT,
  K2BrHeading,
  K2BrSection,
  K2LegalForm,
  K2MappingResult,
  k2_br_mappings_for,
  k2_br_section_for_account,
  k2_legal_form_for,
  k2_legal_form_of,
  map_trial_balances_to_k2,
)
from api.annual_report.statement_rows import build_br_rows
from api.annual_report.types import StatementRow
from api.common.shared_types import EntityType
from api.tests.annual_report.test_ixbrl_snapshots import balance_in_every_br_range
from api.tests.annual_report.trial_balance_years import tb_row, unclosed

type LayoutNode = K2BrSection | K2BrHeading

both_legal_forms = pytest.mark.parametrize("legal_form", ["aktiebolag", "ekonomisk_forening"])


def _mapped(legal_form: K2LegalForm) -> K2MappingResult:
  current, previous = (balance_in_every_br_range(legal_form, Decimal(scale)) for scale in ("1", "0.9"))
  return map_trial_balances_to_k2(current, previous, legal_form=legal_form)


class TestK2BrLayout:
  @both_legal_forms
  def test_puts_every_br_post_in_exactly_one_section(self, legal_form: K2LegalForm) -> None:
    nodes = (*K2_BR_LAYOUT.assets, *K2_BR_LAYOUT.equity_liabilities)
    sections = [section for node in nodes for section in (node.sections if isinstance(node, K2BrHeading) else (node,))]
    times = Counter(concept for section in sections for concept in section.concepts)
    concepts = [mapping.concept for mapping in k2_br_mappings_for(legal_form)]
    assert {concept: times[concept] for concept in concepts} == dict.fromkeys(concepts, 1)

  @both_legal_forms
  def test_has_no_account_in_two_posts(self, legal_form: K2LegalForm) -> None:
    ranges = [each for mapping in k2_br_mappings_for(legal_form) for each in mapping.ranges]
    assert [n for n in range(1000, 3000) if sum(start <= str(n) <= end for start, end in ranges) > 1] == []

  @both_legal_forms
  def test_adds_up_to_the_totals_heading_by_heading(self, legal_form: K2LegalForm) -> None:
    mapping = _mapped(legal_form)

    def total_of(node: LayoutNode) -> Decimal:
      if node.key == "tecknat_ej_inbetalt_kapital":
        return mapping.br["TecknatEjInbetaltKapital"].current
      return getattr(mapping.totals, node.key).current

    def sum_of(nodes: Sequence[LayoutNode]) -> Decimal:
      return sum((total_of(node) for node in nodes), Decimal(0))

    for node in (*K2_BR_LAYOUT.assets, *K2_BR_LAYOUT.equity_liabilities):
      if isinstance(node, K2BrHeading):
        assert total_of(node) == sum_of(node.sections), node.key
    assert mapping.totals.tillgangar.current == sum_of(K2_BR_LAYOUT.assets) > 0
    assert mapping.totals.eget_kapital_skulder.current == sum_of(K2_BR_LAYOUT.equity_liabilities)

  def test_labels_its_headings_as_the_arsredovisning_prints_them_in_the_same_order(self) -> None:
    rows = build_br_rows(_mapped("aktiebolag"))

    def printed(statement: Sequence[StatementRow]) -> list[str]:
      return [row["label"] for row in statement if row.get("is_heading")]

    def headings(nodes: Sequence[LayoutNode]) -> list[str]:
      return [label for node in nodes for label in (node.label, *(s.label for s in (node.sections if isinstance(node, K2BrHeading) else ())))]

    # Tecknat men ej inbetalt kapital is the post above the first heading.
    assert rows.assets[0]["label"] == K2_BR_LAYOUT.assets[0].label
    assert printed(rows.assets) == headings(K2_BR_LAYOUT.assets)[1:]
    assert printed(rows.equity_liabilities) == headings(K2_BR_LAYOUT.equity_liabilities)


class TestK2BrSectionForAccount:
  @pytest.mark.parametrize(
    ("account", "section"),
    [
      ("1070", "immateriella_anlaggningstillgangar"),
      ("1220", "materiella_anlaggningstillgangar"),
      ("1229", "materiella_anlaggningstillgangar"),
      ("1383", "finansiella_anlaggningstillgangar"),
      ("1460", "varulager"),
      ("1510", "kortfristiga_fordringar"),
      ("1630", "kortfristiga_fordringar"),
      ("1790", "kortfristiga_fordringar"),
      ("1690", "tecknat_ej_inbetalt_kapital"),
      ("1930", "kassa_bank"),
      ("2081", "bundet_eget_kapital"),
      ("2091", "fritt_eget_kapital"),
      ("2099", "fritt_eget_kapital"),
      ("2110", "obeskattade_reserver"),
      ("2350", "langfristiga_skulder"),
      ("2440", "kortfristiga_skulder"),
      ("2641", "kortfristiga_skulder"),
      ("2991", "kortfristiga_skulder"),
    ],
  )
  def test_places_the_account_for_an_aktiebolag(self, account: str, section: str) -> None:
    assert k2_br_section_for_account(account, "aktiebolag") == section

  def test_is_none_where_no_post_covers_the_account(self) -> None:
    assert [k2_br_section_for_account(account, "aktiebolag") for account in ("1200", "2010", "2205")] == [None, None, None]

  def test_follows_the_forening_equity_table(self) -> None:
    assert k2_br_section_for_account("2083", "ekonomisk_forening") == "bundet_eget_kapital"
    assert k2_br_section_for_account("2084", "ekonomisk_forening") == "bundet_eget_kapital"
    # Share capital does not exist in a förening: the mapper flags it as unmapped.
    assert k2_br_section_for_account("2081", "ekonomisk_forening") is None
    assert k2_br_section_for_account("1930", "ekonomisk_forening") == "kassa_bank"

  def test_is_none_exactly_for_the_accounts_the_mapper_reports_as_unmapped(self) -> None:
    rows = [tb_row("1200", 100, 0), tb_row("2010", 0, 100), tb_row("1930", 50, 0), tb_row("2099", 0, 50)]
    unmapped = {each.account for each in map_trial_balances_to_k2(unclosed(rows), None).unmapped_accounts}
    accounts = {row["account_number"] for row in rows}
    assert unmapped == {account for account in accounts if k2_br_section_for_account(account, "aktiebolag") is None} == {"1200", "2010"}


@pytest.mark.parametrize(
  ("entity_type", "legal_form"),
  [
    ("ekonomisk_forening", "ekonomisk_forening"),
    ("aktiebolag", "aktiebolag"),
    ("enskild_firma", "aktiebolag"),
    ("ideell_forening", "aktiebolag"),
  ],
)
def test_k2_legal_form_for_maps_member_capital_to_the_forening_table(entity_type: EntityType, legal_form: str) -> None:
  assert k2_legal_form_for(entity_type) == legal_form


@pytest.mark.parametrize(
  ("entity_type", "legal_form"),
  [("ekonomisk_forening", "ekonomisk_forening"), ("aktiebolag", "aktiebolag"), ("enskild_firma", "aktiebolag"), ("unknown", "aktiebolag")],
)
def test_k2_legal_form_of_reads_the_reports_entity_type(entity_type: str, legal_form: str) -> None:
  assert k2_legal_form_of(entity_type) == legal_form
