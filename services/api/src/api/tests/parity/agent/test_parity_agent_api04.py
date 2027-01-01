"""Parity of agent.api.04 with Accounted: what the account selector sends the model and makes of its answers, and the underlag
text rendered from rows, and the chat's system prompt. docs/port/tools/parity/record_agent_api04.py and
record_agent_api04_part3.py record the fixtures."""

import hashlib
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import uuid4

import pytest
from api.agent import repository
from api.agent.categorize import select_account as selector
from api.agent.categorize import underlag
from api.agent.categorize.select_account import select_account
from api.agent.chat import system_prompt
from api.agent.chat.system_prompt import PromptFacts, build_identity_block, flatten_memory_content
from api.agent.intents.registry import AgentIntent, IntentAtoms
from api.ai.types import AiUsage, GenerateStructuredRequest, GenerateStructuredResult
from api.common.js_json import js_stringify
from api.money import from_double
from api.reconciliation import db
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


def prompt_facts(given: dict[str, Any]) -> PromptFacts:
  intent, atoms = given["intent"], given["intent"]["atoms"]

  async def capture(*_args: Any) -> None:
    return None

  return PromptFacts(
    intent=AgentIntent(
      id=intent["id"],
      button_label="x",
      sheet_title=intent["sheetTitle"],
      atoms=IntentAtoms(atoms["mode"], atoms["horizontal"], atoms["includeCompanyVertical"], atoms["includeCompanyModifiers"]),
      tools=[],
      model="m",
      capture=capture,
      prompt_template=lambda _given: "",
    ),
    company_id=uuid4(),
    company_name=given["companyName"],
    first_name=given["firstName"],
    profile_summary=given["profileSummary"],
    ranked_memory=given["rankedMemory"],
    vat_status=given["vatStatus"],
    today=given["today"],
    fiscal_years=given["fiscalYears"],
    locale=given["locale"],
  )


async def test_the_identity_block() -> None:
  for n, case in enumerate(load_parity("agent/identity_block.expected.json.gz").cases):
    given, glossary = case.args
    assert build_identity_block(prompt_facts(given), glossary) == case.result, f"case {n}"


async def test_the_skills_of_the_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
  async def run(_session: Any, read: Callable[[], Awaitable[Any]], _fallback: Any) -> Any:
    return await read()

  monkeypatch.setattr(db, "guarded", run)
  for n, case in enumerate(load_parity("agent/prompt_atoms.expected.json.gz").cases):
    given, registry, profile = case.args
    active = [row for row in registry if row["is_active"]]

    async def index(_session: Any, rows: list[Any] = active) -> list[Any]:
      return rows

    async def bodies(_session: Any, ids: list[str], rows: list[Any] = active) -> dict[str, str]:
      return {row["id"]: row["body"] for row in rows if row["id"] in ids}

    async def chosen(_session: Any, _company_id: Any, profile: Any = profile) -> tuple[list[str], list[str]]:
      return (profile["vertical_atoms"], profile["modifier_atoms"]) if profile else ([], [])

    monkeypatch.setattr(repository, "atom_index", index)
    monkeypatch.setattr(repository, "atom_bodies", bodies)
    monkeypatch.setattr(repository, "company_atoms", chosen)
    prompt = await system_prompt.build_system_prompt(None, prompt_facts(given))  # type: ignore[arg-type]
    actual = {
      "atomsLoaded": prompt.atoms_loaded,
      "marks": [[block["type"], block["cache_control"]] for block in prompt.blocks],
      "skills": prompt.blocks[0]["text"] if len(prompt.blocks) > 1 else None,
    }
    assert actual == case.result, f"case {n}"


async def test_the_flattened_memory() -> None:
  for case in load_parity("agent/flattened_memory.expected.json.gz").cases:
    assert flatten_memory_content(*case.args) == case.result
