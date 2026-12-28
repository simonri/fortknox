"""Port of src/lib/import/__tests__/sie-eg-vat-mapping.test.ts (#2525): accounts labelled EG rather than EU, through the
chain the import wizard runs: decode, parse, suggest the mappings, suggest the momskod from the label. The mapping step's
review gate is the web's: apps/web/src/lib/import/account-vat-treatment.test.ts.

The file is CP437 and not valid UTF-8, as SIE exporters write it. Were "utanför" decoded wrongly, 3045 and 3055 would fall
back to the momskod of a sale within the EU, which a UTF-8 file could not show."""

from pathlib import Path

import pytest
from api.accounts.bas_reference import BAS_REFERENCE
from api.sie.account_mapper import suggest_mappings
from api.sie.parser import parse_sie_file
from api.sie.service import decode_sie_file, detect_sie_encoding
from api.vat.account_vat_treatment import resolve_vat_treatment_ruta, suggest_vat_treatment

FILE = (Path(__file__).parents[1] / "fixtures/sie/eg-eu-bas97.se").read_bytes()


def names() -> dict[str, str]:
  """The source names of the mappings of the file."""
  return {mapping["sourceAccount"]: mapping["sourceName"] for mapping in suggest_mappings(parse_sie_file(decode_sie_file(FILE))["accounts"], BAS_REFERENCE)}


def test_decodes_the_swedish_labels() -> None:
  assert detect_sie_encoding(FILE) == "cp437"
  found = names()
  assert (found["3045"], found["4056"]) == ("Försäljn tjänst utanför EG momsfri", "Inköp varor 25% EG")
  assert "\ufffd" not in "".join(found.values())
  assert len([name for name in found.values() if "EG" in name.split()]) == 11


# Before #2525 the class 3 accounts were suggested exempt (ruta 42) or standard_25 (ruta 05), and those of class 4 nothing.
@pytest.mark.parametrize(
  ("account", "treatment", "rate", "box"),
  [
    ("3045", "export_services", 0, "ruta40"),
    ("3046", "reverse_charge_eu_services", 0, "ruta39"),
    ("3048", "reverse_charge_eu_services", 0, "ruta39"),
    ("3055", "export_goods", 0, "ruta36"),
    # "Treparts": a middleman's onward sale is ruta 38, not 35.
    ("3057", "triangulation_eu_goods", 0, "ruta38"),
    ("3058", "reverse_charge_eu_goods", 0, "ruta35"),
    ("4056", "reverse_charge_eu_goods", 0.25, "ruta20"),
    ("4057", "reverse_charge_eu_goods", 0.12, "ruta20"),
    ("4058", "reverse_charge_eu_goods", 0.06, "ruta20"),
  ],
)
def test_the_label_gives_the_momskod_and_its_ruta(account: str, treatment: str, rate: float, box: str) -> None:
  suggested = suggest_vat_treatment(account, names()[account])
  assert suggested is not None
  assert (suggested["treatment"], suggested["rate"]) == (treatment, rate)
  ruta = resolve_vat_treatment_ruta(suggested["treatment"], int(account[0]), account)
  assert ruta == {"box": box, "side": "credit" if account[0] == "3" else "debit"}


@pytest.mark.parametrize("account", ["4059", "3056"])
def test_a_label_that_does_not_settle_it_gives_none(account: str) -> None:
  """4059, a momsfri purchase from the EU, is not self-assessed: there is nothing to declare. 3056, a momspliktig sale of
  goods to the EU, carries Swedish moms below the OSS threshold and the buyer's above it, which the label cannot tell."""
  assert suggest_vat_treatment(account, names()[account]) is None
