"""src/lib/bokslut/arsredovisning/__tests__/equity-specification-pdf.test.ts: the specification of changes in equity in the
rendered K2 and K3 PDFs. The K2 förvaltningsberättelse prints the roll-forward from last year's balance sheet that ÅRL 6
kap. 2 § andra stycket asks for, from the same specification the K3 document and the K2 iXBRL read. A version saved before
the specification keeps rendering what it stored, and one saved before the K2 taxonomy's row labels keeps the labels it was
signed with."""

from types import SimpleNamespace
from typing import Any, cast

from api.annual_report.equity_specification import EquityEntry, EquityEntryLine, EquityYearInput, build_equity_specification, k2_equity_posts
from api.annual_report.ixbrl.k2_mapper import ConceptAmount, K2MappingResult
from api.tests.annual_report.report_data import Row, disposition, pdf_text, report

TITLE = "Förändring av eget kapital (kr)"


def _tb(account: str, opening: int, closing: int) -> Any:
  return {"account_number": account, "opening_debit": 0, "opening_credit": opening, "closing_debit": 0, "closing_credit": closing}


def _entry(entry_id: str, voucher: str, entry_date: str, source_type: str, *lines: tuple[str, int, int]) -> EquityEntry:
  return EquityEntry(entry_id, voucher, entry_date, None, source_type, None, [EquityEntryLine(*line) for line in lines])


def _balance_sheet() -> K2MappingResult:
  """Only what the specification reads."""
  br = {"Aktiekapital": 25_000, "BalanseratResultat": 50_000, "AretsResultatEgetKapital": 12_345}
  return cast(
    K2MappingResult,
    SimpleNamespace(
      br={concept: ConceptAmount(amount, None) for concept, amount in br.items()},
      totals=SimpleNamespace(eget_kapital=ConceptAmount(87_345, None)),
    ),
  )


SPEC = build_equity_specification(
  posts=k2_equity_posts("aktiebolag"),
  current=EquityYearInput(
    "fp1",
    "2025",
    "2025-01-01",
    "2025-12-31",
    [_tb("2081", 25_000, 25_000), _tb("2098", 40_000, 50_000), _tb("2099", 30_000, 12_345)],
    [
      _entry("je-disp", "A1", "2025-01-01", "result_appropriation", ("2099", 30_000, 0), ("2098", 0, 30_000)),
      _entry("je-utd", "A2", "2025-05-01", "manual", ("2098", 20_000, 0), ("2898", 0, 20_000)),
      _entry("je-close", "A99", "2025-12-31", "year_end", ("8999", 12_345, 0), ("2099", 0, 12_345)),
    ],
  ),
  previous=None,
  balance_sheet=_balance_sheet(),
)


def _report(framework: str, **specification: Any) -> Row:
  """`specification`: the version's equity_specification, when it has one."""
  changes = {"Aktiekapital": 25_000, "Balanserat resultat": 50_000, "Årets resultat": 12_345, "Summa eget kapital": 87_345}
  data = report(
    framework,
    management={
      "flerarsoversikt": [],
      "egen_kapital_changes": [{"label": label, "amount": amount} for label, amount in changes.items()],
      "resultatdisposition_amounts": disposition(retained_earnings=50_000, current_year_result=12_345, total=62_345, carried_forward=62_345),
    },
    income=[],
  )
  data["balansrakning"] |= {"total_assets": 87_345, "total_equity_liabilities": 87_345}
  return data | specification


class TestEquitySpecificationInThePdfs:
  def test_k2_prints_the_roll_forward_from_the_opening_balance_through_the_movements(self) -> None:
    # A report built today says it prints the K2 taxonomy's row labels.
    pdf = pdf_text(_report("k2", equity_specification={**SPEC, "row_labels": "k2"}))
    assert "Belopp vid årets ingång" in pdf
    # The K2 taxonomy's own row labels, as the iXBRL document prints them: "Balanseras i ny räkning" once in the table, once in the
    # resultatdisposition.
    assert pdf.count("Balanseras i ny räkning") == 2
    assert "Vinstutdelning" in pdf
    assert "Disposition enligt stämmans beslut" not in pdf
    assert "Belopp vid årets utgång" in pdf
    assert "-20 000" in pdf
    assert "87 345" in pdf

  def test_k2_a_version_saved_before_the_taxonomys_row_labels_prints_the_labels_it_was_signed_with(self) -> None:
    assert "row_labels" not in SPEC
    pdf = pdf_text(_report("k2", equity_specification=SPEC))
    assert "Disposition enligt stämmans beslut" in pdf
    assert "Utdelning" in pdf
    assert pdf.count("Balanseras i ny räkning") == 1
    assert "Vinstutdelning" not in pdf
    # The same figures either way.
    assert "-20 000" in pdf
    assert "87 345" in pdf

  def test_k2_a_version_saved_before_the_specification_prints_its_year_end_list_as_before(self) -> None:
    pdf = pdf_text(_report("k2"))
    assert "Summa eget kapital" in pdf
    assert "Belopp vid årets ingång" not in pdf

  def test_k3_prints_it_in_forvaltningsberattelsen_by_default_with_no_page_of_its_own(self) -> None:
    pdf = pdf_text(_report("k3", equity_specification=SPEC))
    assert "Belopp vid årets ingång" in pdf
    assert pdf.count(TITLE) == 1
    # K3 keeps its own row labels (K3 6.3), not the K2 taxonomy's.
    assert "Disposition enligt stämmans beslut" in pdf
    assert "Vinstutdelning" not in pdf

  def test_k3_prints_it_as_a_statement_of_its_own_when_chosen(self) -> None:
    pdf = pdf_text(_report("k3", equity_specification={**SPEC, "placement": "separate_statement"}))
    assert pdf.count(TITLE) == 1
    assert "Belopp vid årets utgång" in pdf
