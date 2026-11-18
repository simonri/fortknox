"""Ports of src/lib/parties/__tests__/classify.test.ts (6) and ai-name.test.ts (3)."""

from dataclasses import dataclass
from typing import Any

import pytest
from api.parties import ai_name
from api.parties.ai_name import AiNameReading, ai_name_available, read_counterpart_name
from api.parties.classify import classify_key


class TestClassifyKey:
  @pytest.mark.parametrize(
    ("key", "acct", "expected"),
    [
      ("levfakt beijer byggmaterial 097", "4000", "party"),
      ("leverantörsfaktura från 157 råå bryggeri", "4010", "party"),
      ("loopia", "6542", "party"),
      ("taxi stockholm", "5800", "party"),
      ("inköp av varor", "4010", "category"),
      ("bankkostnad", "6570", "bank"),
      ("baspaket bank", "6570", "bank"),
      ("fika", "7690", "category"),
      ("löneutbetalning anställd 15", "7210", "payroll"),
      ("transaktion betalning mot rapport", "7200", "payroll"),
      ("periodisering av verifikation d19", "5010", "adjustment"),
      ("lagerförändring", "4000", "adjustment"),
      ("bolagsverket ändra bolagsordning", "6991", "authority"),
      ("skattekonto", "6992", "authority"),
      ("klarna", "6570", "intermediary"),
      ("diesel", "5611", "category"),
      ("telefon", "6210", "category"),
    ],
  )
  def test_founder_labelled_examples_one_per_rule(self, key: str, acct: str, expected: str) -> None:
    assert classify_key(key, acct) == expected

  def test_treats_a_card_platform_line_with_a_person_suffix_as_a_party(self) -> None:
    assert classify_key("pleo andreas", "4535") == "party"

  def test_does_not_let_bas_description_examples_make_google_look_generic(self) -> None:
    assert classify_key("cc google co", "5420") == "party"

  def test_returns_unsure_for_an_empty_or_all_noise_key(self) -> None:
    assert classify_key("") == "unsure"
    assert classify_key("12 34") == "unsure"

  def test_keeps_state_fees_and_authorities_out_of_the_party_queue(self) -> None:
    assert classify_key("registeringsavgift finansinspektionen", "6991") == "authority"
    assert classify_key("finansinspektionen", "6991") == "authority"
    assert classify_key("utlägg", "5420") == "category"
    assert classify_key("utlägg anthropic", "5420") == "party"

  def test_reads_a_brand_as_a_party_even_when_the_rest_of_the_text_is_vocabulary(self) -> None:
    assert classify_key("sj biljetter") == "party"
    assert classify_key("circle k diesel") == "party"
    assert classify_key("utlägg") == "category"
    assert classify_key("biljetter") == "category"


@dataclass
class _Result:
  value: Any
  model: str
  usage: Any = None


class _Ai:
  def __init__(self) -> None:
    self.requests: list[Any] = []
    self.answers: list[Any] = []

  async def generate_structured(self, req: Any) -> Any:
    self.requests.append(req)
    answer = self.answers.pop(0)
    if isinstance(answer, Exception):
      raise answer
    return answer


@dataclass
class _Status:
  configured: bool


@pytest.fixture
def ai(monkeypatch: pytest.MonkeyPatch) -> tuple[_Ai, _Status]:
  fake, status = _Ai(), _Status(configured=True)
  monkeypatch.setattr(ai_name, "get_ai_service", lambda: fake)
  monkeypatch.setattr(ai_name, "get_ai_status", lambda: status)
  return fake, status


@pytest.mark.asyncio
class TestReadCounterpartName:
  async def test_reads_the_counterpart_out_of_a_card_memo_and_normalises_country_and_vat(self, ai: tuple[_Ai, _Status]) -> None:
    fake, _ = ai
    fake.answers.append(_Result(value={"name": "Booking.com", "country": "nl", "vat_number": "NL 805734958 B01", "confidence": "high"}, model="test-model"))
    r = await read_counterpart_name(["Hotel at Booking.com K3667 Kortköp/uttag · Hotell, svenskt boende, 12% moms"])
    assert r == AiNameReading(name="Booking.com", country="NL", vat_number="NL805734958B01", confidence="high", model="test-model")
    req = fake.requests[0]
    assert req.tier == "extraction"
    assert "1. Hotel at Booking.com" in req.prompt
    assert req.schema.name == "counterpart_reading"

  async def test_keeps_a_null_name_drops_malformed_country_and_vat_and_sends_at_most_three_distinct_texts(self, ai: tuple[_Ai, _Status]) -> None:
    fake, _ = ai
    fake.answers.append(_Result(value={"name": None, "country": "Sweden", "vat_number": "123", "confidence": "weird"}, model="m"))
    r = await read_counterpart_name(["a", "a", "b", "c", "d"])
    assert r == AiNameReading(name=None, country=None, vat_number=None, confidence="low", model="m")
    assert "3. c" in fake.requests[0].prompt
    assert "4. d" not in fake.requests[0].prompt

  async def test_answers_null_without_a_call_when_no_model_on_empty_input_on_a_bad_answer_and_on_an_error(self, ai: tuple[_Ai, _Status]) -> None:
    fake, status = ai
    status.configured = False
    assert ai_name_available() is False
    assert await read_counterpart_name(["x"]) is None
    assert fake.requests == []
    status.configured = True
    assert await read_counterpart_name(["", "  "]) is None
    fake.answers.append(_Result(value="not an object", model="m"))
    assert await read_counterpart_name(["x"]) is None
    fake.answers.append(RuntimeError("boom"))
    assert await read_counterpart_name(["x"]) is None
