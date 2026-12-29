"""Parity of corporate.api.02 (part 3) with Accounted: the terms of each kind of decision, parsed or refused.
docs/port/tools/parity/record_corporate_api02_payloads.py records the fixtures."""

from dataclasses import asdict
from decimal import Decimal
from typing import Any

from api.corporate.meetings.payloads import AUDITOR_ELECTION_ROLES, BOARD_ELECTION_ROLES, DECISION_PAYLOAD_SCHEMAS, parse_decision_payload
from api.corporate.meetings.types import DECISION_KINDS
from api.tests.parity.conftest import load_parity, parity_diff


def _doubles(value: Any) -> Any:
  """A recorded body as JSON.parse gives it."""
  if isinstance(value, dict):
    return {key: _doubles(item) for key, item in value.items()}
  if isinstance(value, list):
    return [_doubles(item) for item in value]
  return float(value) if isinstance(value, Decimal) else value


def test_the_terms_of_every_kind_of_decision() -> None:
  failures: list[str] = []
  cases = load_parity("corporate/payloads_payload.expected.json.gz").cases
  assert sum(case.result["ok"] for case in cases) > 500
  for index, case in enumerate(cases):
    kind, body = case.args
    check = asdict(parse_decision_payload(kind, _doubles(body)))
    del check["issues" if check["ok"] else "payload"]
    failures += parity_diff(check, case.result, f"case {index} {kind} {str(body)[:150]}")
  report = "\n".join(failures[:30])
  assert not failures, f"{len(failures)} differences\n{report}"


def test_an_amount_is_a_decimal() -> None:
  payload: Any = parse_decision_payload("utdelning", {"amount_per_share": 1.005, "share_count": 1000.0, "total_amount": 1005}).payload
  assert payload == {"amount_per_share": Decimal("1.005"), "share_count": 1000, "total_amount": Decimal(1005)}
  assert [type(value) for value in payload.values()] == [Decimal, int, Decimal]


def test_the_kinds_their_fields_and_the_roles_an_election_fills() -> None:
  recorded = load_parity("corporate/payloads_vocabulary.expected.json.gz").cases[0].result
  assert [[kind, list(schema.model_fields)] for kind, schema in DECISION_PAYLOAD_SCHEMAS.items()] == recorded["fields"]
  assert set(DECISION_PAYLOAD_SCHEMAS) == set(DECISION_KINDS)
  assert (list(BOARD_ELECTION_ROLES), list(AUDITOR_ELECTION_ROLES)) == (recorded["board"], recorded["auditor"])
