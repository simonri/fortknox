"""An SIE file's #ORGNR against the company's number (port of src/lib/import/__tests__/sie-org-number.test.ts)."""

from typing import Any

import pytest
from api.companies.org_number import SourceOrgNumberCheck, compare_source_org_number
from api.sie.import_jobs import SIEJobValidationError
from api.tests.import_export.sie_submission import Submitter
from sqlalchemy import text

BODY = '#RAR 0 20260101 20261231\n#VER "" "" 20260201 "Sale"\n{\n#TRANS 1930 {} 100\n#TRANS 3001 {} -100\n}'


def file_for(org_number: str | None = None) -> str:
  return f'#FLAGGA 0\n#SIETYP 4\n#FNAMN "Example AB"\n{f"#ORGNR {org_number}\n" if org_number else ""}{BODY}'


class TestComparison:
  @pytest.mark.parametrize(
    ("file", "company"),
    [
      ("556677-8899", "5566778899"),
      ("16556677-8899", "5566778899"),
      ("5566778899", "165566778899"),
      ("19800101-1231", "8001011231"),
      (" 556677 8899 ", "556677-8899"),
    ],
  )
  def test_treats_two_spellings_as_one_number(self, file: str, company: str) -> None:
    assert not compare_source_org_number(file, company).mismatch

  def test_flags_two_different_numbers(self) -> None:
    assert compare_source_org_number("556677-8899", "5599887766") == SourceOrgNumberCheck("556677-8899", "5599887766", mismatch=True)

  @pytest.mark.parametrize(("file", "company"), [(None, "5566778899"), ("", "5566778899"), ("556677-8899", None), ("556677-8899", "  ")])
  def test_does_not_compare_when_a_side_is_missing(self, file: str | None, company: str | None) -> None:
    assert not compare_source_org_number(file, company).mismatch

  def test_compares_a_value_that_is_no_org_number_as_written(self) -> None:
    assert compare_source_org_number("SE556677889901", "5566778899").mismatch
    assert not compare_source_org_number("ABC", "ABC").mismatch


async def identify(submit: Submitter, *, settings: str | None = None, company: str | None = None, form: str = "aktiebolag") -> None:
  """The company's number as company_settings and companies hold it."""
  given = {"c": submit.s.company_id, "u": submit.s.user_id, "form": form}
  await submit.session.execute(text("UPDATE companies SET org_number = :o, entity_type = :form WHERE id = :c"), {"o": company, "c": given["c"], "form": form})
  await submit.session.execute(
    text(
      "INSERT INTO company_settings (user_id, company_id, org_number, entity_type) VALUES (:u, :c, :o, :form) "
      + "ON CONFLICT (company_id) DO UPDATE SET org_number = EXCLUDED.org_number, entity_type = EXCLUDED.entity_type"
    ),
    {**given, "o": settings},
  )


@pytest.mark.asyncio
class TestSubmission:
  @staticmethod
  async def refused(submit: Submitter, content: str) -> dict[str, Any] | None:
    with pytest.raises(SIEJobValidationError) as refusal:
      await submit(content)
    assert refusal.value.code == "SIE_IMPORT_ORG_NUMBER_MISMATCH"
    assert await submit.imports() == 0
    return refusal.value.details

  async def test_refuses_another_organisations_file(self, submit: Submitter) -> None:
    await identify(submit, settings="5599887766")
    assert await self.refused(submit, file_for("556677-8899")) == {
      "file_org_number": "556677-8899",
      "company_org_number": "5599887766",
      "file_company_name": "Example AB",
    }

  async def test_admits_it_on_a_confirmation_that_stays_out_of_the_jobs_input(self, submit: Submitter) -> None:
    await identify(submit, settings="5599887766")
    job = await submit(file_for("556677-8899"), confirmOrgNumberMismatch=True)
    # The retry's identity is unchanged; the file's number is kept beside it.
    assert "confirmOrgNumberMismatch" not in job["manifest"]["input"]["options"]
    assert job["manifest"]["originalSource"]["orgNumber"] == "556677-8899"
    assert (await submit(file_for("556677-8899"), confirmOrgNumberMismatch=True))["id"] == job["id"]

  async def test_admits_the_twelve_digit_form_of_the_companys_own_number(self, submit: Submitter) -> None:
    await identify(submit, settings="5566778899")
    assert (await submit(file_for("16556677-8899")))["job_state"] == "queued"

  async def test_admits_a_file_without_a_number(self, submit: Submitter) -> None:
    await identify(submit, settings="5599887766")
    assert (await submit(file_for()))["manifest"]["originalSource"]["orgNumber"] is None

  async def test_admits_a_file_into_a_company_without_a_number(self, submit: Submitter) -> None:
    await identify(submit)
    assert (await submit(file_for("556677-8899")))["job_state"] == "queued"

  async def test_compares_with_the_number_only_company_settings_has(self, submit: Submitter) -> None:
    """In production every company that imported without companies.org_number had one there."""
    await identify(submit, settings="198001011231", form="enskild_firma")
    details = await self.refused(submit, file_for("556677-8899"))
    assert details is not None
    assert details["company_org_number"] == "198001011231"
    assert (await submit(file_for("800101-1231")))["job_state"] == "queued"
