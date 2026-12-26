"""POST /import/sie/parse (port of src/app/api/import/sie/parse/__tests__/route.test.ts).

The company's chart, years, imports and stored mappings are real rows. The parser and the preview's own services are later
chunks' stubs: sie_fakes stands in until they land, and the cases that test those services themselves wait for them.

A file whose text was decoded wrongly upstream and saved again as UTF-8 decodes without error here, so only the artifact
scan can catch it. The mojibake literals are the subject under test and must stay byte-exact."""

from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.common.error_messages import get_error_message
from api.models.user import User
from api.sie import parse_endpoints, service
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.import_export import sie_fakes
from api.tests.parties.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/import/sie/parse"

# The BOM such a re-saved file carries pins the detection to UTF-8.
MOJIBAKE_SIE = "\ufeff" + "\n".join(
  [
    "#FLAGGA 0",
    "#SIETYP 4",
    '#FNAMN "Migrerad AB"',
    "#RAR 0 20240101 20241231",
    '#KONTO 1930 "F”retagskonto"',
    '#KONTO 4056 "Ink”p tj„nster inom EU"',
    '#VER A 1 20240115 "L”neutbetalning"',
    "{",
    "#TRANS 1930 {} -100.00",
    "#TRANS 4056 {} 100.00",
    "}",
  ]
)
CLEAN_SIE = (
  MOJIBAKE_SIE.replace("F”retagskonto", "Företagskonto")
  .replace("Ink”p tj„nster inom EU", "Inköp tjänster inom EU")
  .replace("L”neutbetalning", "Löneutbetalning")
)


@pytest.fixture(autouse=True)
def fakes(monkeypatch: pytest.MonkeyPatch) -> None:
  sie_fakes.install(monkeypatch)


async def _parse(client: httpx.AsyncClient, content: str = CLEAN_SIE, filename: str = "test.se") -> httpx.Response:
  return await client.post(URL, files={"file": (filename, content.encode(), "text/plain")})


async def _preview(client: httpx.AsyncClient, content: str = CLEAN_SIE) -> dict[str, Any]:
  response = await _parse(client, content)
  assert response.status_code == 200, response.text
  return response.json()["preview"]


async def _year(session: AsyncSession, company: UUID, user: User, year: int) -> UUID:
  return await insert_fiscal_period(session, user.id, company, period_start=date(year, 1, 1), period_end=date(year, 12, 31), name=f"Räkenskapsår {year}")


async def _chart(session: AsyncSession, company: UUID, user: User, *numbers: str) -> None:
  """The company's chart is exactly these accounts."""
  await session.execute(text("DELETE FROM chart_of_accounts WHERE company_id = :c"), {"c": company})
  for number in numbers:
    await session.execute(
      text(
        "INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance) "
        + "VALUES (:u, :c, :n, 'Konto', 1, '19', 'asset', 'debit')"
      ),
      {"u": user.id, "c": company, "n": number},
    )


async def _import(session: AsyncSession, company: UUID, user: User, **values: Any) -> str:
  row = {
    "company_id": company,
    "user_id": user.id,
    "filename": "2024.se",
    "file_hash": uuid4().hex,
    "sie_type": 4,
    "status": "completed",
    "fiscal_year_start": date(2024, 1, 1),
    "fiscal_year_end": date(2024, 12, 31),
    "imported_at": datetime(2026, 1, 1, tzinfo=UTC),
    **values,
  }
  statement = f"INSERT INTO sie_imports ({', '.join(row)}) VALUES ({', '.join(f':{c}' for c in row)}) RETURNING id"
  return str((await session.execute(text(statement), row)).scalar_one())


class TestFile:
  async def test_answers_401_when_unauthenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", URL, files={"file": ("test.se", CLEAN_SIE.encode())})).status_code == 401

  async def test_refuses_a_missing_empty_misnamed_or_oversized_file(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    def code(response: httpx.Response) -> tuple[int, str]:
      return response.status_code, response.json()["error"]["code"]

    assert code(await client.post(URL, data={"x": "y"})) == (400, "SIE_PARSE_NO_FILE")
    assert code(await _parse(client, "")) == (400, "SIE_PARSE_EMPTY")
    misnamed = await _parse(client, filename="test.txt")
    assert code(misnamed) == (400, "SIE_PARSE_INVALID_TYPE")
    assert ".si" in misnamed.json()["error"]["message"]
    monkeypatch.setattr(parse_endpoints, "FILE_BYTES", 10)
    assert code(await _parse(client)) == (400, "SIE_PARSE_FILE_TOO_LARGE")

  @pytest.mark.parametrize("filename", ["test.se", "test.sie", "test.si", "TEST.SI"])
  async def test_accepts_every_sie_extension(self, client: httpx.AsyncClient, company: UUID, filename: str) -> None:
    """#2546: SIE 4I files carry .si."""
    assert (await _parse(client, filename=filename)).status_code == 200

  async def test_answers_a_file_that_fails_validation_with_its_errors(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await _parse(client, CLEAN_SIE.replace("#TRANS 4056 {} 100.00", "#TRANS 4056 {} 90.00"))
    assert (response.status_code, response.json()["error"]["code"]) == (400, "SIE_PARSE_VALIDATION_FAILED")
    assert "balanserar inte" in " ".join(response.json()["error"]["details"]["errors"])

  async def test_answers_a_file_that_cannot_be_read_without_the_raw_reason(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    def broken(content: str) -> Any:
      raise RuntimeError("secret detail")

    monkeypatch.setattr(service, "parse_sie_file", broken)
    response = await _parse(client)
    assert (response.status_code, response.json()["error"]["code"]) == (500, "SIE_PARSE_FAILED")
    assert "secret detail" not in response.text


class TestMojibake:
  async def test_warns_without_blocking(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await _parse(client, MOJIBAKE_SIE)
    body = response.json()
    assert (response.status_code, body["success"], body["validation"]["valid"]) == (200, True, True)
    [issue] = [issue for issue in body["parsed"]["issues"] if "felaktigt teckenkodad" in issue["message"]]
    # The line of the first flagged text: #KONTO 1930.
    assert (issue["severity"], issue["line"]) == ("warning", 5)
    assert any("felaktigt teckenkodad" in warning for warning in body["validation"]["warnings"])

  async def test_does_not_warn_of_a_clean_file(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await _parse(client)
    assert (response.status_code, response.json()["success"]) == (200, True)
    assert "felaktigt teckenkodad" not in response.text


class TestMappings:
  async def test_keeps_unused_odd_length_definitions_visible_but_unmapped(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await _parse(client, CLEAN_SIE + '\n#KONTO 999 "Unused"\n#KONTO 193000 "Unused subaccount"')
    body = response.json()
    assert response.status_code == 200
    assert "193000" in [account["number"] for account in body["parsed"]["accounts"]]
    assert [account["number"] for account in body["preview"]["archivedOnlyAccounts"]] == ["999", "193000"]
    assert "193000" not in [mapping["sourceAccount"] for mapping in body["mappings"]]
    assert (body["mappingStats"]["unmapped"], body["preview"]["accountCount"]) == (0, 4)

  async def test_keeps_a_remembered_mapping_past_the_first_1000(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    remember = text(
      "INSERT INTO sie_account_mappings (user_id, company_id, source_account, target_account, confidence, match_type) VALUES (:u, :c, :s, :t, 1, 'manual')"
    )
    rows = [{"u": user.id, "c": company, "s": str(100_000 + i), "t": "1930"} for i in range(1000)]
    await session.execute(remember, [*rows, {"u": user.id, "c": company, "s": "4056", "t": "4010"}])
    response = await _parse(client)
    assert response.status_code == 200
    [mapping] = [mapping for mapping in response.json()["mappings"] if mapping["sourceAccount"] == "4056"]
    assert (mapping["targetAccount"], mapping["isOverride"]) == ("4010", True)


class TestExistingImport:
  async def test_finds_nothing_for_a_new_year(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await _import(session, company, user, status="failed")
    await _import(session, company, user, job_state="undone", job_kind="import", job_phase="undo")
    await _import(session, company, user, fiscal_year_start=date(2023, 1, 1), fiscal_year_end=date(2023, 12, 31))
    body = (await _parse(client)).json()
    assert (body["existingImport"], body["appendOnly"]) == (None, False)

  async def test_offers_a_verifikat_only_file_as_an_append_only(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    """crm#1049: replacing the year with it would drop every verifikat it does not carry."""
    base = await _import(session, company, user)
    append = await _import(session, company, user, base_import_id=UUID(base), imported_at=datetime(2026, 2, 1, tzinfo=UTC))
    body = (await _parse(client)).json()
    # The year's own import, not the newer append to it.
    assert append != base
    assert (body["existingImport"]["id"], body["existingImport"]["fiscal_year_start"], body["appendOnly"]) == (base, "2024-01-01", True)

  async def test_still_parses_a_whole_year_file_as_a_replacement(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    existing = await _import(session, company, user)
    replaced: list[Any] = []

    async def diagnose(*_args: Any, replaces_import_id: str | None = None) -> None:
      replaced.append(replaces_import_id)

    monkeypatch.setattr(service, "diagnose_opening_balance_continuity", diagnose)
    year = "#RAR 0 20240101 20241231"
    body = (await _parse(client, CLEAN_SIE.replace(year, f"{year}\n#UB 0 1930 -100.00\n#RES 0 4056 100.00"))).json()
    assert (body["existingImport"]["id"], body["appendOnly"]) == (existing, False)
    # The books are compared without the import this one replaces.
    assert replaced == [existing]

  async def test_recognises_the_very_same_file(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    file_hash = (await _parse(client)).json()["fileHash"]
    same = await _import(session, company, user, file_hash=file_hash, fiscal_year_start=date(2020, 1, 1), fiscal_year_end=date(2020, 12, 31))
    assert (await _parse(client)).json()["existingImport"]["id"] == same


class TestWithoutAYear:
  PARTIAL = "\n".join(
    [
      "#FLAGGA 0",
      "#SIETYP 4",
      '#PROGRAM "Fortnox" 3.62',
      '#VER B 1 20200115 "Kundfaktura"',
      "{",
      "#TRANS 1510 {} 125.00",
      "#TRANS 3001 {} -125.00",
      "}",
      '#VER C 1 20261103 "Inbetalning"',
      "{",
      "#TRANS 1930 {} 125.00",
      "#TRANS 1510 {} -125.00",
      "}",
    ]
  )

  async def test_says_a_multi_year_file_is_a_partial_export(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await _parse(client, self.PARTIAL, "Kundfakturor och inbetalningar_20200101-20261103.si")
    assert response.status_code == 400
    shown = get_error_message(response.json())
    assert "verifikationerna sträcker sig över mer än ett räkenskapsår (2020-01-15 till 2026-11-03)" in shown
    assert "Exportera i stället hela bokföringen som SIE typ 4" in shown
    assert "skadad" not in shown

  async def test_two_company_years_make_a_partial_export_too(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await _year(session, company, user, 2025)
    await _year(session, company, user, 2026)
    response = await _parse(client, self.PARTIAL.replace("20200115", "20251215").replace("20261103", "20260103"))
    assert "(2025-12-15 till 2026-01-03)" in response.json()["error"]["message"]
    assert "mer än ett räkenskapsår" in response.json()["error"]["message"]

  async def test_uses_the_one_company_year_that_contains_the_verifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    content = self.PARTIAL.replace("20200115", "20260115")
    refused = await _parse(client, content)
    assert "Skapa ett räkenskapsår som omfattar filens datum (2026-01-15 till 2026-11-03) först." in refused.json()["error"]["message"]
    await _year(session, company, user, 2026)
    body = (await _parse(client, content)).json()
    assert (body["parsed"]["stats"]["fiscalYearStart"], body["parsed"]["stats"]["fiscalYearEnd"]) == ("2026-01-01", "2026-12-31")
    assert body["parsed"]["header"]["fiscalYears"] == [{"yearIndex": 0, "start": "2026-01-01", "end": "2026-12-31"}]

  async def test_refuses_a_file_without_a_year_or_verifikat(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await _parse(client, "#SIETYP 4")
    assert (response.status_code, response.json()["error"]["message"]) == (400, "SIE-filen saknar räkenskapsår.")


class TestChart:
  async def test_counts_the_files_accounts_against_the_companys_chart(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await _chart(session, company, user, "1930")
    preview = await _preview(client)
    # Both accounts are mapped, and only one of them is new to this company.
    assert preview["mappingStatus"]["mapped"] == 2
    assert preview["chart"] == {"toCreate": 1, "existing": 1, "sample": [{"number": "4056", "name": "Inköp tjänster inom EU"}]}

  async def test_plans_the_chart_with_and_without_unused_definitions(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    """#63: unused BAS accounts are left out by the option; the company's own 6111 is kept."""
    await _chart(session, company, user, "1930")
    unused = '#KONTO 2440 "Leverantörsskulder"\n#KONTO 6110 "Kontorsmateriel"\n#KONTO 6111 "Egen kostnad"\n#KONTO 1930'
    preview = await _preview(client, CLEAN_SIE.replace("#KONTO 1930", unused))
    assert [account["number"] for account in preview["unusedAccounts"]] == ["2440", "6110"]
    assert [account["number"] for account in preview["unusedOwnAccounts"]] == ["6111"]
    assert (preview["chart"]["toCreate"], preview["chart"]["existing"]) == (4, 1)
    sample = [{"number": "4056", "name": "Inköp tjänster inom EU"}, {"number": "6111", "name": "Egen kostnad"}]
    assert preview["chartUsedOnly"] == {"toCreate": 2, "existing": 1, "sample": sample}

  async def test_adds_no_second_plan_when_every_account_is_used(self, client: httpx.AsyncClient, company: UUID) -> None:
    preview = await _preview(client)
    assert preview["unusedAccounts"] == []
    assert "chartUsedOnly" not in preview


class TestFiscalYear:
  async def test_reports_a_match_when_a_year_contains_the_files(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    period = await _year(session, company, user, 2024)
    assert (await _preview(client))["fiscalYear"] == {"verdict": "match", "periodId": str(period)}

  async def test_reports_create_when_no_year_overlaps(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await _preview(client))["fiscalYear"] == {"verdict": "create", "replacesEmptyPeriodId": None}

  @pytest.mark.needs_stub("api.sie.service.precheck_fiscal_period")
  async def test_reports_the_conflict_the_import_would_refuse(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    period = await insert_fiscal_period(session, user.id, company, period_start=date(2023, 7, 1), period_end=date(2024, 6, 30), name="Räkenskapsår 2024")
    await _draft(session, company, user, period, date(2024, 1, 15))
    fiscal_year = (await _preview(client))["fiscalYear"]
    assert (fiscal_year["verdict"], fiscal_year["existingPeriod"]["id"]) == ("conflict", str(period))
    assert "2024-01-01 till 2024-12-31" in fiscal_year["message"]
    assert "Inställningar → Bokföring → Räkenskapsår" in fiscal_year["message"]


async def _draft(session: AsyncSession, company: UUID, user: User, period: UUID, day: date) -> UUID:
  created = await session.execute(
    text(
      "INSERT INTO journal_entries (user_id, company_id, fiscal_period_id, voucher_number, entry_date, description, source_type, status) "
      + "VALUES (:u, :c, :p, 0, :d, 'x', 'manual', 'draft') RETURNING id"
    ),
    {"u": user.id, "c": company, "p": period, "d": day},
  )
  return created.scalar_one()


async def _posted(session: AsyncSession, company: UUID, user: User, period: UUID, day: date, *lines: tuple[str, int, int]) -> None:
  entry = await _draft(session, company, user, period, day)
  for number, debit, credit in lines:
    await session.execute(
      text("INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:e, :a, :d, :k)"),
      {"e": entry, "a": number, "d": debit, "k": credit},
    )
  await session.execute(text("UPDATE journal_entries SET status = 'posted', voucher_number = 1 WHERE id = :e"), {"e": entry})


class TestOpeningBalance:
  """crm#1099: a year imported on top of earlier bookkeeping opens on the carried-forward balance, not the file's #IB."""

  SECOND_YEAR = "\n".join(
    [
      "#FLAGGA 0",
      "#SIETYP 4",
      '#FNAMN "Migrerad AB"',
      "#RAR 0 20190101 20191231",
      "#RAR -1 20180101 20181231",
      '#KONTO 1930 "Företagskonto"',
      '#KONTO 2990 "Övriga upplupna kostnader"',
      '#KONTO 3001 "Försäljning"',
      "#UB -1 1930 1000.00",
      "#UB -1 2990 -1000.00",
      "#IB 0 1930 1036.00",
      "#IB 0 2990 -1036.00",
      '#VER A 1 20190115 "Försäljning"',
      "{",
      "#TRANS 1930 {} 100.00",
      "#TRANS 3001 {} -100.00",
      "}",
    ]
  )

  async def test_passes_the_comparison_on_and_leaves_an_unreadable_one_out(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    answers: list[dict[str, Any] | None] = [{"carriedForward": True, "differences": []}, None]

    async def diagnose(*_args: Any, **_options: Any) -> dict[str, Any] | None:
      return answers.pop(0)

    monkeypatch.setattr(service, "diagnose_opening_balance_continuity", diagnose)
    assert (await _preview(client, self.SECOND_YEAR))["openingBalanceContinuity"] == {"carriedForward": True, "differences": []}
    assert "openingBalanceContinuity" not in await _preview(client, self.SECOND_YEAR)

  @pytest.mark.needs_stub("api.sie.service.diagnose_opening_balance_continuity")
  async def test_shows_the_accounts_that_will_open_on_another_amount(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    earlier = await _year(session, company, user, 2018)
    await _year(session, company, user, 2019)
    await _posted(session, company, user, earlier, date(2018, 6, 1), ("1930", 1000, 0), ("2990", 0, 1000))
    assert (await _preview(client, self.SECOND_YEAR))["openingBalanceContinuity"] == {
      "carriedForward": True,
      "differences": [
        {"account": "1930", "file": 1036, "books": 1000, "difference": -36},
        {"account": "2990", "file": -1036, "books": -1000, "difference": 36},
      ],
      # The books open on the file's own #UB -1: the file's #IB is the side that is off.
      "fileOpeningOff": True,
      "sourceEdits": [
        {"account": "1930", "previousClosing": 1000, "opening": 1036, "difference": 36},
        {"account": "2990", "previousClosing": -1000, "opening": -1036, "difference": -36},
      ],
      "missingYears": [],
      "noVouchers": False,
    }

  @pytest.mark.needs_stub("api.sie.service.diagnose_opening_balance_continuity")
  async def test_books_the_files_balance_without_earlier_activity(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await _year(session, company, user, 2019)
    continuity = (await _preview(client, self.SECOND_YEAR))["openingBalanceContinuity"]
    assert (continuity["carriedForward"], continuity["differences"]) == (False, [])


class TestOrgNumber:
  @pytest.mark.parametrize(("file_org", "company_org", "mismatch"), [("556677-8899", "5599887766", True), ("16556677-8899", "5566778899", False)])
  async def test_compares_the_files_number_with_the_companys(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, file_org: str, company_org: str, mismatch: bool
  ) -> None:
    await session.execute(text("UPDATE companies SET org_number = :o WHERE id = :c"), {"o": company_org, "c": company})
    preview = await _preview(client, CLEAN_SIE.replace("#RAR", f"#ORGNR {file_org}\n#RAR"))
    assert (preview["orgNumberMismatch"], preview["companyOrgNumber"]) == (mismatch, company_org)

  async def test_reports_no_mismatch_for_a_file_without_a_number(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    period = await _year(session, company, user, 2024)
    preview = await _preview(client)
    assert preview["orgNumberMismatch"] is False
    assert preview["fiscalYear"] == {"verdict": "match", "periodId": str(period)}
