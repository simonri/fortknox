"""The skattekonto payment reference, dedup identity and the momsuppgift against Accounted, recorded by docs/port/tools/parity/record_skatteverket.py.
The matcher: test_parity_skattekonto_match.py."""

from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest
from api.common.dates import today_iso_stockholm
from api.common.invariants.org_number import FilingIdentityError
from api.companies.entity_type import ENTITY_TYPES, EntityType
from api.customers import personal_number_shape
from api.money import round_ore
from api.reports import service as reports_service
from api.skatteverket.mappers import MOMSUPPGIFT_FIELD_BY_RUTA, rutor_to_momsuppgift
from api.skatteverket.skattekonto_dedup import KeyedFileRow, MatchedFileRow, assign_file_dedup_keys, compute_dedup_key, content_signature, partition_file_rows
from api.skatteverket.skattekonto_link import evaluate_skattekonto_link, skattekonto_entry_net, skattekonto_link_refusal
from api.skatteverket.skattekonto_ocr import generate_skattekonto_ocr
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.skatteverket.doors import filed_amounts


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


def keyed_json(entry: KeyedFileRow) -> dict[str, Any]:
  return {"row": entry.row, "index": entry.index, "dedupKey": entry.dedup_key}


def matched_json(entry: MatchedFileRow) -> dict[str, Any]:
  return {"row": entry.row, "index": entry.index, "existingId": entry.existing_id}


def test_a_statement_files_keys(parity_fixture: Any, assert_parity: Any) -> None:
  fixture = parity_fixture("skatteverket/skattekonto_file_keys.expected.json.gz")
  assert_parity(lambda rows: [keyed_json(entry) for entry in assign_file_dedup_keys(rows)], fixture)


def test_a_statement_file_against_the_table(parity_fixture: Any, assert_parity: Any) -> None:
  def partition(keyed: list[dict[str, Any]], existing: list[dict[str, Any]]) -> dict[str, Any]:
    found = partition_file_rows([KeyedFileRow(entry["row"], entry["index"], entry["dedupKey"]) for entry in keyed], existing)
    return {
      "toInsert": [keyed_json(entry) for entry in found.to_insert],
      "promotions": [matched_json(entry) for entry in found.promotions],
      "duplicates": [matched_json(entry) for entry in found.duplicates],
    }

  fixture = parity_fixture("skatteverket/skattekonto_file_partition.expected.json.gz")
  for part in ("toInsert", "promotions", "duplicates"):
    assert any(case.result[part] for case in fixture.cases)
  assert_parity(partition, fixture)


def test_linking_rows_to_a_verifikat(parity_fixture: Any, assert_parity: Any) -> None:
  def judge(lines: list[dict[str, Any]], linked: list[Any], added: list[Any], allow_remainder: bool, account: str) -> dict[str, Any]:
    linked, added = [Decimal(amount) for amount in linked], [Decimal(amount) for amount in added]
    evaluation = evaluate_skattekonto_link(lines, linked, added, allow_remainder=allow_remainder, account=account)
    entry = skattekonto_entry_net(lines, account)
    refusal = None
    if not evaluation["ok"]:
      refusal = skattekonto_link_refusal(
        evaluation,
        entry_net=entry["net"],
        rows_total=round_ore(sum(added, Decimal(0))),
        row_count=len(added),
        already_linked=len(linked),
        linked_total=round_ore(sum(linked, Decimal(0))),
        linked_ids=[f"held-{index}" for index in range(len(linked))],
        account=account,
      )
    shown = {"missingSide" if key == "missing_side" else key: value for key, value in evaluation.items()}
    return {"evaluation": shown, "entry": {"net": entry["net"], "hasLine": entry["has_line"]}, "refusal": refusal}

  fixture = parity_fixture("skatteverket/skattekonto_link.expected.json.gz")
  evaluations = [case.result["evaluation"] for case in fixture.cases]
  assert {evaluation["via"] for evaluation in evaluations} == {None, "line", "entry_total", "lines", "partial"}
  assert {evaluation["reason"] for evaluation in evaluations} == {None, "no_account_line", "wrong_direction", "not_settled"}
  assert_parity(judge, fixture)


def test_the_momsuppgift(parity_fixture: Any, assert_parity: Any, monkeypatch: pytest.MonkeyPatch) -> None:
  """JSON has no -0, so the sign of a zero net is not compared."""
  fake_if_stubbed(monkeypatch, reports_service, "build_filed_amounts", filed_amounts)
  fixture = parity_fixture("skatteverket/momsuppgift.expected.json.gz")
  assert {field for case in fixture.cases for field in case.result} == set(MOMSUPPGIFT_FIELD_BY_RUTA.values())
  assert_parity(rutor_to_momsuppgift, fixture, signed_zero=False)
