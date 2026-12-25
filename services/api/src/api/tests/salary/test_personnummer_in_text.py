"""Port of src/lib/salary/__tests__/personnummer-in-text.test.ts (9 cases): every personnummer in a third party's text
is masked, and nothing else is."""

import pytest
from api.salary.personnummer import mask_personnummer_in_text


class TestMaskPersonnummerInText:
  @pytest.mark.parametrize(
    ("text", "masked"),
    [
      # A 12-digit personnummer, with or without a separator.
      ("Fel för 190001010000.", "Fel för 19000101-XXXX."),
      ("Fel för 19000101-0000", "Fel för 19000101-XXXX"),
      ("Fel för 19000101+0000", "Fel för 19000101-XXXX"),
      # A samordningsnummer (day + 60).
      ("id 190001610000", "id 19000161-XXXX"),
      # Every occurrence.
      ("190001010000 och 200012310000", "19000101-XXXX och 20001231-XXXX"),
      # A space before the last four digits.
      ("Fel för 19000101 0000.", "Fel för 19000101-XXXX."),
      # The 10-digit forms, keeping YYMMDD.
      ("Fel för 000101-0000.", "Fel för 000101-XXXX."),
      ("Fel för 000101+0000", "Fel för 000101-XXXX"),
      ("Fel för 0001010000", "Fel för 000101-XXXX"),
      ("samordningsnummer 000161-0000", "samordningsnummer 000161-XXXX"),
    ],
  )
  def test_masks_every_form_and_occurrence(self, text: str, masked: str) -> None:
    assert mask_personnummer_in_text(text) == masked

  @pytest.mark.parametrize(
    "text",
    [
      # An employer id, an amount and a longer digit run.
      "Arbetsgivare 165560000000",
      "Belopp 1000000",
      "Referens 11900010100001",
      # An impossible month.
      "199013010000",
      # An organisationsnummer in both forms (third digit 2 or more).
      "Org 556000-0000 och 5560000000",
      # An already masked value.
      "19000101-XXXX",
    ],
  )
  def test_leaves_anything_else_alone(self, text: str) -> None:
    assert mask_personnummer_in_text(text) == text

  def test_never_half_masks_its_own_output(self) -> None:
    assert mask_personnummer_in_text(mask_personnummer_in_text("190001010000")) == "19000101-XXXX"
