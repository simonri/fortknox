"""Port of src/extensions/general/skatteverket/__tests__/agi-kontrollrapport.test.ts."""

import json
from typing import Any

from api.skatteverket.agi_kontrollrapport import first_agi_kontroll_message, summarize_agi_kontrollrapport

PNR = "190001010000"
EMPLOYER = "165560000000"


def kontroll(**rapport: Any) -> dict[str, Any]:
  kontrollfel = {
    "felkategori": "Kontroll",
    "uppgiftsTyp": "IU",
    "textNyckel": "IU_001",
    "textTyp": "FEL",
    "identifierare": PNR,
    "specifikationsnummer": 1,
    "felmeddelande": f"Individuppgift för {PNR[:8]}-{PNR[8:]} saknar ruta 001.",
    "felstatus": "STOPP",
  }
  period = {"period": "202610", "antalIU": 1, "antalHU": 1, "antalFel": 1, "antalVarningar": 0, "kontrollfel": [kontrollfel]}
  return {
    "status": "DONE_REJECTED",
    "inlamnad": "2026-10-06T10:00:00Z",
    "antalUppgifter": 2,
    "kontrolleradeUppgifter": 2,
    "kontrollrapport": {
      "filstorlek": 1000,
      "filnamn": "agi.xml",
      "inkanal": "eFIL",
      "status": "FAILED",
      "antalFel": 2,
      "antalVarningar": 0,
      "bearbetningsfel": [],
      "valideringsfel": [{"felmeddelande": f"Fältkod 001 saknas för {PNR}", "arbetsgivare": EMPLOYER}],
      "redovisningsperioder": [{"arbetsgivare": EMPLOYER, "perioder": [period]}],
      **rapport,
    },
  }


def summary_of(answer: dict[str, Any]) -> dict[str, Any]:
  summary = summarize_agi_kontrollrapport(answer)
  assert summary is not None
  return summary


class TestSummarizeAgiKontrollrapport:
  def test_keeps_status_counts_and_every_message_with_personnummer_masked(self) -> None:
    summary = summary_of(kontroll())
    assert (summary["kontrollresultat_status"], summary["status"], summary["antalFel"]) == ("DONE_REJECTED", "FAILED", 2)
    assert summary["valideringsfel"] == [{"felmeddelande": "Fältkod 001 saknas för 19000101-XXXX"}]
    assert summary["redovisningsperioder"] == [
      {
        "period": "202610",
        "antalFel": 1,
        "antalVarningar": 0,
        "kontrollfel": [
          {
            "felkategori": "Kontroll",
            "uppgiftsTyp": "IU",
            "textNyckel": "IU_001",
            "specifikationsnummer": 1,
            "identifierare": "19000101-XXXX",
            "felmeddelande": "Individuppgift för 19000101-XXXX saknar ruta 001.",
            "felstatus": "STOPP",
          }
        ],
      }
    ]
    assert summary["truncated"] is False
    said = json.dumps(summary)
    assert PNR not in said
    assert EMPLOYER not in said

  def test_answers_none_when_skatteverket_sent_no_kontrollrapport(self) -> None:
    assert summarize_agi_kontrollrapport({**kontroll(), "kontrollrapport": None}) is None

  def test_caps_a_long_list_and_flags_it_as_truncated(self) -> None:
    summary = summary_of(kontroll(valideringsfel=[{"felmeddelande": f"Fel {i}"} for i in range(60)]))
    assert len(summary["valideringsfel"]) == 50
    assert summary["truncated"] is True


class TestFirstAgiKontrollMessage:
  def test_picks_the_first_validation_message(self) -> None:
    assert first_agi_kontroll_message(summary_of(kontroll())) == "Fältkod 001 saknas för 19000101-XXXX"

  def test_falls_back_to_the_first_kontrollfel_without_validation_errors(self) -> None:
    assert first_agi_kontroll_message(summary_of(kontroll(valideringsfel=[]))) == "Individuppgift för 19000101-XXXX saknar ruta 001."

  def test_is_none_for_no_summary(self) -> None:
    assert first_agi_kontroll_message(None) is None
