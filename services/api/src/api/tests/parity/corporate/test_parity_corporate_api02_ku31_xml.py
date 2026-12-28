"""Parity of corporate.api.02 (part 1) with Accounted: the KU31 file byte for byte, and its checks.
docs/port/tools/parity/record_corporate_api02_ku31_xml.py records the fixtures."""

from typing import Any

import pytest
from api.corporate.capital import ku31_xml
from api.tests.parity.conftest import load_parity, parity_diff


def _cases(name: str) -> list[Any]:
  cases = load_parity(f"corporate/ku31_{name}.expected.json.gz").cases
  assert cases
  return list(cases)


def test_the_file_and_every_rule_it_breaks() -> None:
  written = 0
  for case in _cases("file"):
    (file,) = case.args
    assert not parity_diff(ku31_xml.validate_ku31_file(file), case.result["issues"], str(file)[:300])
    if case.result["xml"] is None:
      with pytest.raises(ku31_xml.Ku31ValidationError):
        ku31_xml.build_ku31_xml(file)
    else:
      assert ku31_xml.build_ku31_xml(file) == case.result["xml"]
      written += 1
  assert written > 50


def test_the_checks_every_kontrolluppgifter_file_shares() -> None:
  for case in _cases("common"):
    assert not parity_diff(ku31_xml.validate_ku_common(*case.args, "KU20"), case.result, str(case.args)[:300])


def test_the_kind_of_an_identity_number() -> None:
  for case in _cases("identity"):
    assert ku31_xml.person_identity_kind(*case.args) == case.result, case.args
