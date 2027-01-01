"""The model's pick and what it is made from, until agent.api.04 ports them: fakes of api.agent.categorize's stubs."""

from dataclasses import dataclass
from typing import Any

import pytest
from api.agent.categorize import gather, select_account
from api.agent.categorize.select_account import AccountSelection
from api.tests.agent.conftest import Calls

CANDIDATE = {"account": "5410", "label": "Material", "vatTreatment": "standard_25", "source": "counterparty_template", "confidence": 0.9}


def selection(**over: Any) -> AccountSelection:
  values: dict[str, Any] = {
    "account": "5410",
    "category": None,
    "vat_treatment": "standard_25",
    "vat_case": "domestic",
    "reverse_charge": False,
    "reverse_charge_kind": None,
    "confidence": 0.86,
    "model_confidence": "high",
    "agreement": 1,
    "reasoning": "r",
    "choice": {"kind": "candidate", "account": "5410"},
    "model": "qwen3.8",
    "prompt_sha256": None,
    "from_candidate": True,
  }
  return AccountSelection(**{**values, **over})


@dataclass
class Model:
  underlag: Calls
  candidates: Calls
  select: Calls


def install(monkeypatch: pytest.MonkeyPatch) -> Model:
  model = Model(underlag=Calls("Kvitto: Biltema, totalt 499 SEK."), candidates=Calls([CANDIDATE]), select=Calls(selection()))
  monkeypatch.setattr(gather, "gather_underlag", model.underlag)
  monkeypatch.setattr(gather, "gather_candidates", model.candidates)
  monkeypatch.setattr(select_account, "select_account", model.select)
  return model
