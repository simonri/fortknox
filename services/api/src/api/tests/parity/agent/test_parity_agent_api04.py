"""Parity of agent.api.04 with Accounted: what the account selector sends the model and makes of its answers, and the underlag
text rendered from rows. docs/port/tools/parity/record_agent_api04.py records the fixtures."""

import hashlib
from typing import Any

import pytest
from api.agent.categorize import select_account as selector
from api.agent.categorize import underlag
from api.agent.categorize.select_account import select_account
from api.ai.types import AiUsage, GenerateStructuredRequest, GenerateStructuredResult
from api.common.js_json import js_stringify
from api.money import from_double
from api.tests.parity.conftest import load_parity, parity_diff

pytestmark = pytest.mark.asyncio


class Model:
  def __init__(self, picks: list[Any]) -> None:
    self.picks = list(picks)
    self.asked: list[GenerateStructuredRequest] = []

  async def generate_structured(self, request: GenerateStructuredRequest) -> GenerateStructuredResult:
    self.asked.append(request)
    return GenerateStructuredResult(value=self.picks.pop(0), model="m", usage=AiUsage())


async def test_the_selected_accounts(monkeypatch: pytest.MonkeyPatch) -> None:
  for n, case in enumerate(load_parity("agent/selected_accounts.expected.json.gz").cases):
    given, picks = case.args
    model = Model(picks)
    monkeypatch.setattr(selector, "get_ai_service", lambda model=model: model)
    tx = given["transaction"]
    chosen = await select_account(
      company_id=None,
      transaction={"merchant_name": tx.get("merchantName"), **{key: tx.get(key) for key in ("description", "amount", "date", "currency")}},
      underlag=given.get("underlag"),
      candidates=given["candidates"],
      entity_type=given["entityType"],
      vat_registered=given.get("vatRegistered"),
      samples=given.get("samples"),
    )
    request = model.asked[-1]
    assert request.system is not None
    actual = {
      "selection": {
        "account": chosen.account,
        "category": chosen.category,
        "vatTreatment": chosen.vat_treatment,
        "vatCase": chosen.vat_case,
        "reverseCharge": chosen.reverse_charge,
        "reverseChargeKind": chosen.reverse_charge_kind,
        "confidence": from_double(chosen.confidence),
        "modelConfidence": chosen.model_confidence,
        "agreement": from_double(chosen.agreement),
        "reasoning": chosen.reasoning,
        "choice": dict(chosen.choice),
        "promptSha256": chosen.prompt_sha256,
        "fromCandidate": chosen.from_candidate,
      },
      "system": hashlib.sha256(js_stringify(request.system).encode()).hexdigest(),
      "message": [{"role": "user", "content": request.prompt}],
      "schema": request.schema.json_schema,
      "max_tokens": request.max_tokens,
    }
    assert not parity_diff(actual, case.result), f"case {n}"


async def test_the_gathered_underlag(monkeypatch: pytest.MonkeyPatch) -> None:
  for n, case in enumerate(load_parity("agent/gathered_underlag.expected.json.gz").cases):
    receipts, inbox, document = case.args

    async def read(_session: Any, sql: str, _params: Any, rows: list[Any] = [receipts, inbox, [document] if document else []]) -> list[Any]:  # noqa: B006
      return rows[0 if "FROM receipts" in sql else 1 if "invoice_inbox_items" in sql else 2]

    monkeypatch.setattr(underlag, "_read", read)
    assert await underlag.gather_underlag(None, "c", "t", "d") == case.result, f"case {n}"  # type: ignore[arg-type]
