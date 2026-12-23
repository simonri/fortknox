"""The agent module's stored-read helpers as their TS bodies (src/lib/agent/categorize/read.ts, read-shape.ts and
candidates.ts at f55bc8614), installed while api.agent.service still raises PortStub (fake_if_stubbed), so the cases run the
real port once agent.api.04 lands."""

import re
from collections.abc import Mapping
from typing import Any

import pytest
from api.accounts.client_account_names import get_account_name
from api.agent import service as agent_service
from api.bookkeeping.proposal import account_proposal, slate_account
from api.tests.banking.batch_fakes import load_reads, read_is_fresh
from api.tests.ledger.owner_fakes import fake_if_stubbed

_SLATE_SOURCES = {"counterparty": "counterparty_template", "rule": "mapping_rule", "precedent": "history"}


def candidate_from_proposal(p: Mapping[str, Any]) -> dict[str, Any]:
  booking = p["booking"]
  vat = None if p.get("vat_unknown") else booking["vat_treatment"] if booking["kind"] == "account" else p.get("vat_treatment")
  return {
    "account": slate_account(p),
    "label": p["name_sv"],
    "vatTreatment": vat,
    **({"vatUnknown": True} if p.get("vat_unknown") else {}),
    "source": _SLATE_SOURCES.get(p["source"], "pattern"),
    "confidence": p["confidence"],
    **({"matchReason": p["description_sv"]} if p.get("description_sv") else {}),
  }


def _first_sentence(reasoning: str) -> str:
  match = re.match(r"^.*?[.!?](?=\s|$)", reasoning.strip())
  return match[0] if match else reasoning.strip()


def assistant_suggestion_from_read(read: Mapping[str, Any], tx: Mapping[str, Any], entity_type: str | None = None) -> dict[str, Any] | None:
  """Without the parts no case here reads: categoryForAccount's own category and withUnknownVat."""
  account = read.get("account")
  if not account:
    return None
  candidate = next((c for c in read["candidates"] if c["account"] == account), None)
  return account_proposal(
    {
      "id": f"assistant:{tx['id']}",
      "source": "assistant",
      "account": account,
      "label": candidate["label"] if candidate else get_account_name(account),
      "category": read["category"],
      "vat_treatment": read["vat_treatment"] if read["vat_treatment"] is not None else "exempt",
      "reverse_charge_kind": read.get("reverse_charge_kind"),
      "amount": tx["amount"],
      "confidence": read["confidence"],
      "description": _first_sentence(read["reasoning"]),
      "has_underlag": read["has_underlag"],
    }
  )


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  for name, fake in (
    ("load_reads", load_reads),
    ("read_is_fresh", read_is_fresh),
    ("assistant_suggestion_from_read", assistant_suggestion_from_read),
    ("candidate_from_proposal", candidate_from_proposal),
  ):
    fake_if_stubbed(monkeypatch, agent_service, name, fake)
