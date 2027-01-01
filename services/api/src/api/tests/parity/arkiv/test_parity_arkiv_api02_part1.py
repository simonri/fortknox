"""Parity of arkiv.api.02 part 1 with Accounted: the fact vocabulary, the facts a record and the sources of record assert, a
proposed fact's params, merchant keys, the company graph and the subgraph around a record.
docs/port/tools/parity/record_arkiv_api02_part1.py records the fixtures."""

from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict
from decimal import Decimal
from typing import Any

from api.agent.pending.schemas.arkiv_propose_fact import ArkivProposeFactParams
from api.arkiv.facts.derive import derive_facts
from api.arkiv.facts.derive_company import CompanyFactInputs, Counterparty, LedgerLine, LoanBalance, company_facts_from
from api.arkiv.graph.build import draw_company_graph
from api.arkiv.graph.merchant_key import is_payment_text, merchant_key, merchant_label
from api.arkiv.graph.neighbourhood import neighbourhood_of
from api.arkiv.numbers import json_ready
from api.arkiv.predicates import PREDICATES
from api.common.zod import safe_parse, zod_output
from api.tests.parity.conftest import ParityCase, load_parity, parity_diff


def _cases(name: str) -> list[ParityCase]:
  cases = load_parity(f"arkiv/{name}.expected.json.gz").cases
  assert cases
  return cases


def test_the_vocabulary() -> None:
  assert [asdict(p) for p in PREDICATES.values()] == _cases("predicates")[0].result


def test_the_facts_of_a_record() -> None:
  dated = 0
  for case in _cases("record_facts"):
    schema_type, payload, review_fields = case.args
    facts = [asdict(f) for f in derive_facts(schema_type=schema_type, payload=payload, review_fields=review_fields)]
    assert not parity_diff(facts, case.result, str(case.args))
    dated += any(f["valid_from"] for f in facts)
  assert dated >= 20


def _company_facts(raw: dict[str, Any]) -> list[dict[str, Any]]:
  inputs = CompanyFactInputs(
    today=raw["today"],
    lines=[LedgerLine(account, day, Decimal(debit), Decimal(credit)) for account, day, debit, credit in raw["lines"]],
    loan_balances=[LoanBalance(loan["account"], Decimal(loan["balance"])) for loan in raw["loanBalances"]],
    account_name=raw["account_names"].get,
    active_employees=raw["activeEmployees"],
    accounting_method=raw["accountingMethod"],
    fiscal_year_start_month=raw["fiscalYearStartMonth"],
    tic=raw["tic"],
    bank_connections=raw["bankConnections"],
    counterparties=[Counterparty(c["name"], Decimal(c["flow"]), c.get("ref")) for c in raw["counterparties"]],
    held_by_higher_trust=set(raw["held"]),
  )
  return [asdict(f) for f in company_facts_from(inputs)]


def test_the_facts_of_the_sources_of_record() -> None:
  seen: Counter[str] = Counter()
  for case in _cases("company_facts"):
    facts = _company_facts(case.args[0])
    assert not parity_diff(facts, case.result, str(case.args))
    seen.update({f["predicate"] for f in facts})
  assert len(seen) == 12
  assert min(seen.values()) >= 10


def test_a_proposed_facts_params() -> None:
  accepted = 0
  for case in _cases("propose_fact_params"):
    parsed = safe_parse(ArkivProposeFactParams, json_ready(case.args[0]))
    if parsed.error is not None:
      issue = parsed.error.issues[0]
      actual: Any = [".".join(str(p) for p in issue.path), issue.message]
    else:
      actual = zod_output(parsed.data)
      accepted += 1
    assert json_ready(actual) == json_ready(case.result), case.args
  assert accepted >= 20


def test_one_key_per_merchant() -> None:
  for case in _cases("merchant"):
    key = merchant_key(case.args[0])
    assert [key, merchant_label(case.args[0]), is_payment_text(key)] == case.result, case.args


def _drawn(graph: Mapping[str, Any]) -> dict[str, Any]:
  """The graph without its instant; a weight can be a logarithm, whose last bit is the math library's own."""
  return {key: value for key, value in graph.items() if key != "computed_at"} | {
    "nodes": [{**n, "weight": round(Decimal(n["weight"]), 12)} for n in graph["nodes"]]
  }


def test_the_company_graph_and_the_subgraph_around_a_record() -> None:
  seen: Counter[str] = Counter()
  for case in _cases("company_graph"):
    today, rows, refs = case.args
    graph = draw_company_graph("co-1", today, rows)
    assert not parity_diff(_drawn(graph), _drawn(case.result["drawn"]), today)
    around = [
      found and [found["capped"], [n["ref"] for n in found["nodes"]], len(found["links"]), found["text"]]
      for found in (neighbourhood_of(graph, ref, 2) for ref in refs)
    ]
    assert not parity_diff(around, case.result["around"], today)
    seen.update({f"node.{n['kind']}" for n in graph["nodes"]} | {f"link.{link['kind']}" for link in graph["links"]})
  assert len(seen) == 13 + 9
