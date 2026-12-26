"""The skattekonto payment reference and dedup identity against Accounted, recorded by docs/port/tools/parity/record_skatteverket.py."""

from datetime import datetime
from typing import Any

import pytest
from api.common.dates import today_iso_stockholm
from api.common.invariants.org_number import FilingIdentityError
from api.companies.entity_type import ENTITY_TYPES, EntityType
from api.customers import personal_number_shape
from api.skatteverket.skattekonto_dedup import compute_dedup_key, content_signature
from api.skatteverket.skattekonto_ocr import generate_skattekonto_ocr


def test_the_payment_reference(parity_fixture: Any, assert_parity: Any, monkeypatch: pytest.MonkeyPatch) -> None:
  def generate_at(now_iso: str, number: str, entity_type: EntityType) -> dict[str, str]:
    now = datetime.fromisoformat(now_iso)
    monkeypatch.setattr(personal_number_shape, "today_iso_stockholm", lambda at=None: today_iso_stockholm(at or now))
    try:
      return {"ocr": generate_skattekonto_ocr(number, entity_type)}
    except FilingIdentityError as error:
      return {"refused": error.code, "message": str(error)}

  fixture = parity_fixture("skatteverket/skattekonto_ocr.expected.json.gz")
  assert {case.args[2] for case in fixture.cases if "ocr" in case.result} == set(ENTITY_TYPES)
  assert {case.args[2] for case in fixture.cases if "refused" in case.result} == set(ENTITY_TYPES)
  assert_parity(generate_at, fixture)


def test_the_dedup_key(parity_fixture: Any, assert_parity: Any) -> None:
  fixture = parity_fixture("skatteverket/skattekonto_dedup_key.expected.json.gz")
  assert {case.result.split(":")[0] for case in fixture.cases} == {"id", "h"}
  assert_parity(compute_dedup_key, fixture, args=lambda args: [{key: value for key, value in args[0].items() if repr(value) != "UNDEFINED"}])


def test_the_content_signature(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(content_signature, parity_fixture("skatteverket/skattekonto_content_signature.expected.json.gz"))
