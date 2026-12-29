"""Port of src/lib/import/__tests__/sie-valuta.test.ts. #VALUTA names the currency of every amount in the file, SEK when it
is absent. The books are in kronor and the import never converts, so a file in another currency is refused at the preview,
at the submission and in the worker, before anything is written (accounted#58)."""

from pathlib import Path

import pytest
from api.settings import settings
from api.sie.file_currency import sie_currency_refusal
from api.sie.file_validation import validate_sie_file
from api.sie.import_jobs import SIEJobValidationError
from api.sie.parser import parse_sie_file
from api.sie.service import validate_sie_job_input
from api.tests.import_export.sie_files import mapping
from api.tests.import_export.sie_submission import submit_untouched

EUR_FILE = (Path(__file__).parents[1] / "fixtures/sie/valuta-eur.se").read_text()
OPTIONS = {"filename": "eur.se", "createFiscalPeriod": False, "importOpeningBalances": True, "importTransactions": True}
MAPPINGS = [mapping(number, number) for number in ("1930", "2081", "3001")]


def test_the_preview_refuses_the_file_naming_the_currency() -> None:
  parsed = parse_sie_file(EUR_FILE)
  assert parsed["header"]["currency"] == "EUR"
  validation = validate_sie_file(parsed)
  assert validation["valid"] is False
  assert (
    "SIE-filens belopp är i EUR (#VALUTA EUR). Fortknox bokför bara i svenska kronor, och beloppen skulle bokföras som kronor utan omräkning, "
    + "så filen importeras inte. Exportera bokföringen i SEK om källsystemet kan det."
  ) in validation["errors"]


def test_the_input_of_a_job_refuses_it() -> None:
  with pytest.raises(SIEJobValidationError, match=r"SIE-filens belopp är i EUR \(#VALUTA EUR\)\."):
    validate_sie_job_input(EUR_FILE, parse_sie_file(EUR_FILE), MAPPINGS, OPTIONS)


@pytest.mark.asyncio
async def test_the_submission_refuses_it_before_it_touches_the_database(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "SIE_IMPORT_JOBS", "true")
  with pytest.raises(SIEJobValidationError, match="#VALUTA EUR"):
    await submit_untouched(EUR_FILE, MAPPINGS, **OPTIONS)


@pytest.mark.parametrize("content", [EUR_FILE.replace("#VALUTA EUR", "#VALUTA SEK"), EUR_FILE.replace("#VALUTA EUR\n", "")], ids=["SEK", "absent"])
def test_admits_the_same_file_in_kronor(content: str) -> None:
  assert content != EUR_FILE
  parsed = parse_sie_file(content)
  assert parsed["header"]["currency"] == "SEK"
  assert validate_sie_file(parsed)["valid"] is True
  validate_sie_job_input(content, parsed, MAPPINGS, OPTIONS)


@pytest.mark.parametrize(("currency", "refused"), [("SEK", None), ("sek", None), (" SEK ", None), ("", None), ("EUR", "EUR"), ("usd", "USD")])
def test_reads_the_currency_in_any_case(currency: str, refused: str | None) -> None:
  refusal = sie_currency_refusal({"currency": currency})
  assert refusal is None if refused is None else f"#VALUTA {refused}" in (refusal or "")


def test_reads_a_quoted_currency_as_a_bare_one() -> None:
  refusal = sie_currency_refusal(parse_sie_file(EUR_FILE.replace("#VALUTA EUR", '#VALUTA "EUR"'))["header"])
  assert "#VALUTA EUR" in (refusal or "")
