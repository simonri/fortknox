"""Port of src/lib/reports/ink2/__tests__/official-ink2s-fields.test.ts (3 cases).

Every INK2S field code the engine emits must exist in Skatteverket's official field table (INK2S_SKV2002-33-01-24-04, 2025P4
package, valid through 2026P3), transcribed in official_ink2s_fields.json, and must sit on the row the code is documented to
carry. Accounted's #2686: the taxable result was filed on 8020/8021 (4.17/4.18, värdeminskningsavdrag byggnader and
markanläggningar) instead of 7670/7770 (4.15/4.16), so every generated BLANKETTER.SRU left the result rows empty and put the
amount in the building-depreciation fields.
"""

import json
import re
from pathlib import Path
from typing import Any

from api.tax import ink2
from api.tax.ink2.sru_generator import generate_sru_submission
from api.tests.tax.ink2_sru_helpers import INK2S_NUMERIC_CODES, extract_block, make_declaration

FIELDS: dict[str, dict[str, Any]] = json.loads((Path(ink2.__file__).parent / "official_ink2s_fields.json").read_text())["fields"]

# The row each emitted code is meant to carry, as documented in types.py.
EMITTED_INK2S_ROWS: dict[str, str | None] = {
  "7011": None,
  "7012": None,
  "7650": "4.1",
  "7750": "4.2",
  "7651": "4.3a",
  "7652": "4.3b",
  "7653": "4.3c",
  "7753": "4.5b",
  "7754": "4.5c",
  "7654": "4.6a",
  "7673": "4.6d",
  "7763": "4.14a",
  "7666": "4.9",
  "7765": "4.9",
  "7670": "4.15",
  "7770": "4.16",
}


def blanketter(**amounts: int) -> str:
  ink2s = {**dict.fromkeys(INK2S_NUMERIC_CODES, 0), **{code.removeprefix("f"): amount for code, amount in amounts.items()}}
  return generate_sru_submission(make_declaration(ink2={"7104": 0}, ink2s=ink2s))["blanketterSru"]


class TestInk2sFieldCodesAgainstTheOfficialSkatteverketTable:
  def test_emits_only_codes_that_exist_on_ink2s_each_on_its_documented_row(self) -> None:
    # The TS types the table by INK2SRutor's keys; here the file with every field set says which codes are emitted.
    block = extract_block(blanketter(**{f"f{code}": 1 for code in INK2S_NUMERIC_CODES}), "INK2S")
    assert set(re.findall(r"#UPPGIFT (\d+) ", block)) == set(EMITTED_INK2S_ROWS)
    for code, row in EMITTED_INK2S_ROWS.items():
      assert code in FIELDS, f"SRU code {code} is not an INK2S field"
      assert FIELDS[code]["row"] == row, f"SRU code {code} sits on row {FIELDS[code]['row']}"

  def test_files_the_taxable_result_on_7670_and_7770_never_on_the_depreciation_fields(self) -> None:
    assert FIELDS["7670"]["label"].startswith("Överskott (flyttas till p. 1.1")
    assert FIELDS["7770"]["label"].startswith("Underskott (flyttas till p. 1.2")
    assert FIELDS["8020"]["row"] == "4.17"
    assert FIELDS["8021"]["row"] == "4.18"

    surplus = blanketter(f7650=500_000, f7670=406_000)
    assert "#UPPGIFT 7670 406000" in surplus
    assert not re.search(r"#UPPGIFT 802[01] ", surplus)

    deficit = blanketter(f7750=20_000, f7770=94_000)
    assert "#UPPGIFT 7770 94000" in deficit
    assert "#UPPGIFT 7670" not in deficit
    assert not re.search(r"#UPPGIFT 802[01] ", deficit)

  def test_never_files_both_7670_and_7770_in_one_block(self) -> None:
    assert "7770" in FIELDS["7670"]["rule"]
    assert "7670" in FIELDS["7770"]["rule"]
    sru = blanketter(f7670=1_000)
    assert "#UPPGIFT 7670 1000" in sru
    assert "#UPPGIFT 7770" not in sru
