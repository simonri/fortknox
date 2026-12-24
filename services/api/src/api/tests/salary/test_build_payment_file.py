"""Port of src/lib/salary/payment/__tests__/build-payment-file.test.ts (50 of 51 cases): buildSalaryPaymentFile, the shared
loader and precondition gate behind the dashboard payment-file downloads, the bank list and the v1 endpoint.

The TS queued the builder's reads and asserted the query order and the insert/update calls; here the run, company,
settings and roster are real rows, the generators are real, and each case asserts what the database holds afterwards
(the archived salary_payment_files row, the run's payment_file_format stamp). A missing companies row is an empty
temporary `companies` table shadowing the real one for the builder's unqualified read. The TS's generator throw came
from a payment date the queued mock carried as '24/4 2026'; a DATE column cannot hold that, so the real throw here is
an LB payee whose specification number is past the five digits an utbetalningsnummer holds (the generator's
own refusal).

Not ported: "reads the settings again without the agreement id while its column is not there yet", since
tolerateMissingNordeaAgreementId is not (DECISIONS, salary.delta.02).
"""

import hashlib
import re
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.accounts.ops import sqlstate
from api.cash_accounts.nordea import NORDEA_AGREEMENT_ID_MISSING_SV, NORDEA_SIGNER_ID_MISSING_SV
from api.models.user import User
from api.salary.payment.build_payment_file import (
  SALARY_PAYMENT_FILE_ALLOWED_STATUSES,
  SWEDBANK_IDS_MISSING_SV,
  build_salary_payment_file,
  salary_payment_file_refusal,
  salary_payment_message_id,
)
from api.tests.salary.conftest import (
  count,
  insert_cash_account,
  insert_employee,
  insert_row,
  insert_run,
  insert_run_employee,
  refuse,
  rename_table,
  row,
  salary_entry,
)
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SETTINGS: dict[str, Any] = {
  "company_name": "Bolaget AB",
  "iban": "SE4550000000058398257466",
  "bic": None,
  "bankgiro": "5050-1055",
  "preferred_payment_format": "bg_lb",
}

ANNA: dict[str, Any] = {"first_name": "Anna", "last_name": "A", "clearing_number": "6000", "bank_account_number": "1234567", "specification_number": 1}
# Invented numbers. Sara and Sven are the support-ticket shape (crm#174): a 5-digit Swedbank clearing with a 10-digit
# account, 11 account digits, which the old TK54 layout's 10-wide field refused.
SARA = {"first_name": "Sara", "last_name": "S", "clearing_number": "8327-9", "bank_account_number": "9612345678", "specification_number": 2}
SVEN = {"first_name": "Sven", "last_name": "T", "clearing_number": "81059", "bank_account_number": "9698765432", "specification_number": 3}
# Accepted by the old 5-11 digit rule; names no payable account in any format.
LEGACY = {"first_name": "Lena", "last_name": "L", "clearing_number": "5037", "bank_account_number": "96123456789", "specification_number": 4}


def digest(content: str, encoding: str) -> str:
  """SHA-256 hex over `content` encoded the way the download sends it."""
  return hashlib.sha256(content.encode(encoding)).hexdigest()


@pytest_asyncio.fixture
async def company(session: AsyncSession, company: UUID) -> UUID:
  """The company with its seeded 1930, which has no IBAN of its own: a pain.001 pays from the settings IBAN."""
  await insert_cash_account(session, company)
  return company


async def set_company(session: AsyncSession, company: UUID, *, org_number: str | None = "556000-0000", settings: dict[str, Any] | None = None) -> None:
  await session.execute(text("UPDATE companies SET name = 'Onboarding Name AB', org_number = :o WHERE id = :c"), {"o": org_number, "c": company})
  values = {**SETTINGS, **(settings or {})}
  assignments = ", ".join(f"{k} = :{k}" for k in values)
  await session.execute(text(f"UPDATE company_settings SET {assignments} WHERE company_id = :c"), {**values, "c": company})


async def run_of(session: AsyncSession, company: UUID, user: User, *, status: str = "approved", **values: Any) -> UUID:
  return await insert_run(session, company, user.id, period_month=4, payment_date="2026-04-24", status=status, **values)


async def on_run(
  session: AsyncSession,
  company: UUID,
  user: User,
  run_id: UUID,
  employee: dict[str, Any],
  *,
  net: float = 20000,
  tax: float = 6000,
  override: float | None = None,
) -> str:
  """An employee with the given name and bank details on the run, paid `net` after `tax` (and the override)."""
  employee_id = await insert_employee(session, company, user.id, personnummer=f"19020{employee['specification_number']:07d}", **employee)
  extra = {} if override is None else {"tax_withheld_override": override, "override_reason": "Jämkning enligt beslut"}
  await insert_run_employee(session, company, run_id, employee_id, net_salary=net, tax_withheld=tax, **extra)
  return str(employee_id)


async def build(
  session: AsyncSession, company: UUID, user: User, run_id: UUID | str, file_format: str | None = None, dry_run: bool = False, **version: Any
) -> dict[str, Any]:
  return await build_salary_payment_file(
    session,
    company_id=company,
    run_id=str(run_id),
    user_id=user.id,
    file_format=file_format,  # type: ignore[arg-type]
    dry_run=dry_run,
    **version,
  )


async def archived(session: AsyncSession, run_id: UUID) -> int:
  return await count(session, "SELECT count(*) FROM salary_payment_files WHERE salary_run_id = :r", r=run_id)


async def stamp(session: AsyncSession, run_id: UUID) -> tuple[Any, Any]:
  stored = await row(session, "salary_runs", run_id)
  return stored["payment_file_format"], stored["payment_file_generated_at"]


class TestBuildSalaryPaymentFile:
  async def test_exposes_the_status_gate_the_dashboard_routes_use(self) -> None:
    assert list(SALARY_PAYMENT_FILE_ALLOWED_STATUSES) == ["approved", "paid", "booked"]

  async def test_loads_archives_the_file_and_stamps_the_run(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company)
    run_id = await run_of(session, company, user)
    await on_run(session, company, user, run_id, ANNA)

    result = await build(session, company, user, run_id, "pain001")

    assert result["ok"] is True
    assert (result["format"], result["filename"], result["contentType"], result["charset"]) == (
      "pain001",
      "pain001_lon_2026-04.xml",
      "application/xml",
      "utf-8",
    )
    assert (result["employeeCount"], result["totalAmount"], result["paymentDate"], result["stamped"]) == (1, 20000, "2026-04-24", True)
    assert isinstance(result["generatedAt"], str)
    # Sender name follows company_settings.company_name, not companies.name.
    assert "<Nm>Bolaget AB</Nm>" in result["content"]
    assert "Onboarding Name AB" not in result["content"]
    # BIC derived from the IBAN's bank code (SEB) since none is saved.
    assert "<BIC>ESSESESS</BIC>" in result["content"]
    assert any("ESSESESS" in w for w in result["warnings"])
    assert {k: v for k, v in result["payer"]["cashAccount"].items() if k != "cash_account_id"} == {
      "name": "Företagskonto (SEK)",
      "ledger_account": "1930",
      "iban_last4": "7466",
    }

    # Archived as one WORM row carrying the exact content and a digest over its UTF-8 bytes.
    file_row = await row(session, "salary_payment_files", result["paymentFileId"])
    assert {k: file_row[k] for k in ("company_id", "salary_run_id", "user_id", "format", "filename", "content_type", "charset")} == {
      "company_id": company,
      "salary_run_id": run_id,
      "user_id": user.id,
      "format": "pain001",
      "filename": "pain001_lon_2026-04.xml",
      "content_type": "application/xml",
      "charset": "utf-8",
    }
    assert file_row["content"] == result["content"]
    assert file_row["sha256"] == digest(result["content"], "utf-8") == result["sha256"]
    assert file_row["byte_size"] == len(result["content"].encode("utf-8")) == result["byteSize"]
    assert (str(file_row["payment_date"]), file_row["employee_count"], file_row["total_amount"]) == ("2026-04-24", 1, 20000)

    fmt, generated_at = await stamp(session, run_id)
    assert fmt == "pain001"
    assert generated_at == file_row["generated_at"]

  async def test_falls_back_to_the_preferred_payment_format_when_no_format_is_given(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company)
    run_id = await run_of(session, company, user)
    # A Latin-1 name makes the encoding observable: the LB digest is over ISO 8859-1 bytes.
    await on_run(session, company, user, run_id, {**ANNA, "last_name": "Sjöberg"})

    result = await build(session, company, user, run_id)

    assert result["ok"] is True
    assert (result["format"], result["filename"], result["charset"]) == ("bg_lb", "bg_lb_lon_2026-04.txt", "iso-8859-1")
    assert result["content"].startswith("11")
    assert "Sjöberg" in result["content"]
    assert result["sha256"] == digest(result["content"], "latin-1")
    assert result["sha256"] != digest(result["content"], "utf-8")
    assert result["byteSize"] == len(result["content"].encode("latin-1"))
    file_row = await row(session, "salary_payment_files", result["paymentFileId"])
    assert (file_row["format"], file_row["content_type"], file_row["charset"], file_row["sha256"], file_row["byte_size"]) == (
      "bg_lb",
      "text/plain",
      "iso-8859-1",
      result["sha256"],
      result["byteSize"],
    )

  async def test_defaults_to_pain001_without_a_settings_row_and_reports_settings_missing(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await run_of(session, company, user)
    await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
    result = await build(session, company, user, run_id)
    assert (result["ok"], result["code"], result["format"]) == (False, "SETTINGS_MISSING", "pain001")

  async def test_reports_run_not_found_and_run_not_ready(self, session: AsyncSession, user: User, company: UUID) -> None:
    missing = await build(session, company, user, uuid4(), "pain001")
    assert (missing["ok"], missing["code"]) == (False, "RUN_NOT_FOUND")

    run_id = await run_of(session, company, user, status="review")
    not_ready = await build(session, company, user, run_id, "pain001")
    assert (not_ready["ok"], not_ready["code"]) == (False, "RUN_NOT_READY")
    assert not_ready["details"] == {"current_status": "review", "allowed_statuses": ["approved", "paid", "booked"]}

  async def test_reports_company_not_found_after_loading_settings(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company)
    run_id = await run_of(session, company, user)
    await session.execute(text("CREATE TEMP TABLE companies (id uuid, name text, org_number text)"))
    result = await build(session, company, user, run_id, "pain001")
    assert (result["ok"], result["code"]) == (False, "COMPANY_NOT_FOUND")

  async def test_requires_an_iban_then_a_saved_or_derivable_bic_on_the_paying_account(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await run_of(session, company, user)
    await set_company(session, company, settings={"iban": "  "})
    no_iban = await build(session, company, user, run_id, "pain001")
    account_id = (await session.execute(text("SELECT id FROM cash_accounts WHERE company_id = :c"), {"c": company})).scalar_one()
    account = {"cash_account_id": str(account_id), "name": "Företagskonto (SEK)", "ledger_account": "1930"}
    assert (no_iban["code"], no_iban["details"]["field"]) == ("IBAN_MISSING", "iban")
    assert no_iban["details"]["account"] == {**account, "iban_last4": None}
    assert no_iban["details"]["message"] == (
      "Betalfilen betalar från Företagskonto (SEK) (1930), men kontot saknar IBAN. "
      + "Fyll i kontots IBAN under Inställningar → Fakturor, Bankkonton för kundfakturor."
    )

    # A foreign IBAN names no bank by its code, and nothing else does either.
    await set_company(session, company, settings={"iban": "DK5000400440116243"})
    no_bic = await build(session, company, user, run_id, "pain001")
    assert (no_bic["code"], no_bic["details"]["field"]) == ("BIC_MISSING", "bic")
    assert no_bic["details"]["account"] == {**account, "iban_last4": "6243"}

  async def test_requires_a_valid_bankgiro_for_bg_lb(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await run_of(session, company, user)
    await set_company(session, company, settings={"bankgiro": "123-4567"})
    invalid = await build(session, company, user, run_id, "bg_lb")
    assert (invalid["code"], invalid["details"]) == ("BANKGIRO_INVALID", {"field": "bankgiro", "value": "123-4567"})

    # A missing settings row counts as a missing bankgiro.
    await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
    assert (await build(session, company, user, run_id, "bg_lb"))["code"] == "BANKGIRO_MISSING"

  async def test_reports_no_employees_for_an_empty_roster(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company)
    run_id = await run_of(session, company, user)
    assert (await build(session, company, user, run_id, "pain001"))["code"] == "NO_EMPLOYEES"

  async def test_blocks_on_missing_bank_details_only_for_employees_with_a_positive_payout(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company)
    run_id = await run_of(session, company, user)
    await on_run(session, company, user, run_id, ANNA)
    zero = {"first_name": "Noll", "last_name": "N", "clearing_number": None, "bank_account_number": None, "specification_number": 5}
    await on_run(session, company, user, run_id, zero, net=0, tax=0)
    result = await build(session, company, user, run_id, "pain001")
    assert result["ok"] is True
    assert result["employeeCount"] == 1
    assert any("0 kr" in w for w in result["warnings"])

    blocked_run = await insert_run(session, company, user.id, period_month=5, status="approved")
    anna_id = await on_run(session, company, user, blocked_run, {**ANNA, "bank_account_number": None, "specification_number": 6})
    blocked = await build(session, company, user, blocked_run, "pain001")
    assert (blocked["ok"], blocked["code"]) == (False, "EMPLOYEE_BANK_MISSING")
    assert blocked["details"] == {"employee_count": 1, "employees": [{"employee_id": anna_id, "name": "Anna A"}]}
    assert await stamp(session, blocked_run) == (None, None)

  async def test_honors_tax_withheld_override_in_the_payout(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company)
    run_id = await run_of(session, company, user)
    await on_run(session, company, user, run_id, ANNA, override=5500)
    result = await build(session, company, user, run_id, "pain001")
    assert result["totalAmount"] == 20500
    assert '<InstdAmt Ccy="SEK">20500.00</InstdAmt>' in result["content"]

  async def test_maps_a_generator_throw_to_generator_failed_with_a_swedish_message_and_no_stamp(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company)
    run_id = await run_of(session, company, user)
    await on_run(session, company, user, run_id, {**ANNA, "specification_number": 100000})
    result = await build(session, company, user, run_id, "bg_lb")
    assert (result["ok"], result["code"]) == (False, "GENERATOR_FAILED")
    assert "Anna A: saknar ett giltigt specifikationsnummer" in str(result["details"]["message"])
    assert await stamp(session, run_id) == (None, None)
    assert await archived(session, run_id) == 0

  async def test_carries_a_5_digit_swedbank_clearing_with_a_10_digit_account_in_the_lb_file(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company)
    run_id = await run_of(session, company, user)
    for employee in (ANNA, SARA, SVEN):
      await on_run(session, company, user, run_id, employee)

    result = await build(session, company, user, run_id, "bg_lb")

    assert result["ok"] is True
    assert result["employeeCount"] == 3
    lines = [line for line in result["content"].split("\r\n") if line]
    assert [line[:2] for line in lines] == ["11", "40", "14", "40", "14", "40", "14", "29"]
    # Sara: TK40 with clearing 8327 and the 11 account digits in the 12-wide field.
    assert lines[3][12:28] == "8327099612345678"
    # The utbetalningsnummer is built on the specification number: distinct per employee.
    assert len({line[6:12] for line in (lines[1], lines[3], lines[5])}) == 3
    assert await archived(session, run_id) == 1

  async def test_pays_the_same_employees_with_pain001(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company)
    run_id = await run_of(session, company, user)
    for employee in (ANNA, SARA, SVEN):
      await on_run(session, company, user, run_id, employee)
    result = await build(session, company, user, run_id, "pain001")
    assert result["ok"] is True
    assert result["employeeCount"] == 3
    assert "<Id>99612345678</Id>" in result["content"]

  @pytest.mark.parametrize("file_format", ["pain001", "bg_lb"])
  async def test_names_an_employee_whose_stored_details_name_no_payable_account(
    self, session: AsyncSession, user: User, company: UUID, file_format: str
  ) -> None:
    await set_company(session, company)
    run_id = await run_of(session, company, user)
    await on_run(session, company, user, run_id, ANNA)
    lena = await on_run(session, company, user, run_id, LEGACY)
    result = await build(session, company, user, run_id, file_format)
    assert (result["ok"], result["code"]) == (False, "EMPLOYEE_BANK_INVALID")
    assert result["details"]["employee_count"] == 1
    assert result["details"]["employees"] == [{"employee_id": lena, "name": "Lena L", "problem": "account_format"}]
    assert result["details"]["message"] == "Lena L: kontonumret är ogiltigt (5-10 siffror, utan clearingnummer). Rätta bankuppgifterna."
    assert "96123456789" not in str(result["details"])
    assert await archived(session, run_id) == 0

  async def test_reports_an_invalid_clearing_as_employee_bank_invalid(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company)
    run_id = await run_of(session, company, user)
    anna = await on_run(session, company, user, run_id, {**ANNA, "clearing_number": "12"})
    result = await build(session, company, user, run_id, "pain001")
    assert (result["ok"], result["code"]) == (False, "EMPLOYEE_BANK_INVALID")
    assert result["details"]["employees"] == [{"employee_id": anna, "name": "Anna A", "problem": "clearing_format"}]
    assert await stamp(session, run_id) == (None, None)

  async def test_a_dry_run_reports_the_same_refusal(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company)
    run_id = await run_of(session, company, user)
    await on_run(session, company, user, run_id, LEGACY)
    assert (await build(session, company, user, run_id, "bg_lb", dry_run=True))["code"] == "EMPLOYEE_BANK_INVALID"

  async def test_ignores_the_bank_details_of_an_employee_with_no_payout(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company)
    run_id = await run_of(session, company, user)
    await on_run(session, company, user, run_id, ANNA)
    await on_run(session, company, user, run_id, LEGACY, net=0, tax=0)
    result = await build(session, company, user, run_id, "bg_lb")
    assert result["ok"] is True
    assert result["employeeCount"] == 1

  async def test_dry_run_builds_the_file_but_never_stamps(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company)
    run_id = await run_of(session, company, user)
    await on_run(session, company, user, run_id, ANNA)
    result = await build(session, company, user, run_id, "pain001", dry_run=True)
    assert result["ok"] is True
    assert "<Document" in result["content"]
    assert (result["generatedAt"], result["stamped"], result["paymentFileId"]) == (None, False, None)
    # The digest is a pure function of the content, so the preview carries it.
    assert result["sha256"] == digest(result["content"], "utf-8")
    assert await archived(session, run_id) == 0
    assert await stamp(session, run_id) == (None, None)

  async def test_fails_with_archive_failed_and_never_stamps_when_the_archive_insert_fails(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company)
    run_id = await run_of(session, company, user)
    await on_run(session, company, user, run_id, ANNA)
    await refuse(session, "salary_payment_files", when="BEFORE INSERT", message="permission denied", errcode="42501")
    result = await build(session, company, user, run_id, "pain001")
    assert (result["ok"], result["code"], result["format"]) == (False, "ARCHIVE_FAILED", "pain001")
    assert sqlstate(result["cause"]) == "42501"
    # The file must not be handed out unarchived, and the run is not stamped.
    assert await stamp(session, run_id) == (None, None)

  async def test_refuses_the_file_while_a_bank_payment_of_the_run_is_live(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company)
    run_id = await run_of(session, company, user)
    await on_run(session, company, user, run_id, ANNA)
    await refuse(
      session,
      "salary_payment_files",
      when="BEFORE INSERT",
      message="salary run is paid through the bank",
      errcode="23514",
      hint="salary_run_in_bank_payment",
    )
    result = await build(session, company, user, run_id, "pain001")
    assert (result["ok"], result["code"], result["format"]) == (False, "IN_BANK_PAYMENT", "pain001")
    assert await stamp(session, run_id) == (None, None)
    assert salary_payment_file_refusal(result) == {"code": "SALARY_RUN_IN_BANK_PAYMENT", "details": {"format": "pain001"}}

  async def test_returns_db_error_with_the_stage_when_a_read_fails(self, session: AsyncSession, user: User, company: UUID) -> None:
    await rename_table(session, "salary_runs")
    result = await build(session, company, user, uuid4(), "pain001")
    assert (result["ok"], result["code"], result["stage"]) == (False, "DB_ERROR", "run")

  async def test_still_returns_the_file_when_the_stamp_update_fails(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company)
    run_id = await run_of(session, company, user)
    await on_run(session, company, user, run_id, ANNA)
    await refuse(session, "salary_runs", when="BEFORE UPDATE", message="permission denied", errcode="42501")
    result = await build(session, company, user, run_id, "pain001")
    assert result["ok"] is True
    assert result["stamped"] is False
    assert "<Document" in result["content"]
    assert await archived(session, run_id) == 1


def refused(code: str, fields: list[str], message: str) -> dict[str, Any]:
  return {"ok": False, "code": code, "format": "pain001", "details": {"fields": fields, "message": message}}


class TestNordeaDebtor:
  """Nordea refuses a pain.001 whose InitgPty is not its Signer ID, and rejects one whose Dbtr is not its CCM agreement id
  (crm#1530): the builder asks for both before anything is generated and passes them on."""

  SETTINGS: dict[str, Any] = {"bic": "NDEASESS", "nordea_signer_id": "NB10000123456", "nordea_agreement_id": "NB123456"}

  # The runs of the refusals are empty: the ids are asked for before NO_EMPLOYEES could answer.
  async def test_refuses_a_missing_signer_id_before_loading_employees(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company, settings={**self.SETTINGS, "nordea_signer_id": None})
    run_id = await run_of(session, company, user)
    result = await build(session, company, user, run_id, "pain001")
    assert result == refused("NORDEA_SIGNER_ID_MISSING", ["nordea_signer_id"], NORDEA_SIGNER_ID_MISSING_SV)
    assert await archived(session, run_id) == 0
    assert await stamp(session, run_id) == (None, None)

  async def test_refuses_when_only_the_ccm_agreement_id_is_missing(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company, settings={**self.SETTINGS, "nordea_agreement_id": None})
    result = await build(session, company, user, await run_of(session, company, user), "pain001")
    assert result == refused("NORDEA_AGREEMENT_ID_MISSING", ["nordea_agreement_id"], NORDEA_AGREEMENT_ID_MISSING_SV)

  async def test_maps_the_refusal_to_the_missing_bank_details_code(self) -> None:
    details = {"fields": ["nordea_signer_id"], "message": NORDEA_SIGNER_ID_MISSING_SV}
    assert salary_payment_file_refusal({"ok": False, "code": "NORDEA_SIGNER_ID_MISSING", "format": "pain001", "details": details}) == {
      "code": "SALARY_RUN_PAYMENT_FILE_MISSING_BANK_DETAILS",
      "reason": "NORDEA_SIGNER_ID_MISSING",
      "details": {"format": "pain001", "problem": "nordea_signer_id_missing", **details},
    }

  async def test_names_the_sender_by_the_signer_id_and_the_debtor_by_the_agreement_id(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company, settings=self.SETTINGS)
    run_id = await run_of(session, company, user)
    await on_run(session, company, user, run_id, ANNA)
    result = await build(session, company, user, run_id, "pain001")
    assert result["ok"] is True
    assert "<Othr><Id>NB10000123456</Id><SchmeNm><Cd>CUST</Cd></SchmeNm></Othr>" in result["content"]
    debtor = re.search(r"<Dbtr>[\s\S]*?</Dbtr>", result["content"])
    assert debtor is not None
    assert "<Othr><Id>NB123456</Id><SchmeNm><Cd>BANK</Cd></SchmeNm></Othr>" in debtor[0]
    assert "<Ctry>SE</Ctry>" in debtor[0]


class TestSwedbankDebtor:
  """Swedbank refuses a pain.001 without its own SignerID and Corporate Pay id (crm#1117): the builder asks for them before
  anything is generated, and passes them, the company town and each employee's town to the generator."""

  SETTINGS: dict[str, Any] = {
    "bic": "SWEDSESS",
    "city": "Uppsala",
    "swedbank_signer_id": "260637712ORI0003",
    "swedbank_corporate_pay_id": "260637712CPO0001",
  }

  async def test_refuses_missing_ids_before_loading_employees(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company, settings={**self.SETTINGS, "swedbank_signer_id": None, "swedbank_corporate_pay_id": "  "})
    run_id = await run_of(session, company, user)
    result = await build(session, company, user, run_id, "pain001")
    assert result == refused("SWEDBANK_IDS_MISSING", ["swedbank_signer_id", "swedbank_corporate_pay_id"], SWEDBANK_IDS_MISSING_SV)
    assert await archived(session, run_id) == 0
    assert await stamp(session, run_id) == (None, None)

  async def test_also_asks_a_company_whose_paying_account_is_at_a_savings_bank_by_its_iban(self, session: AsyncSession, user: User, company: UUID) -> None:
    # The settings still name another bank: the paying account decides.
    await set_company(session, company, settings={**self.SETTINGS, "bic": "HANDSESS", "swedbank_corporate_pay_id": None})
    await session.execute(text("UPDATE cash_accounts SET payee_iban = 'SE6480000832790000012345' WHERE company_id = :c"), {"c": company})
    result = await build(session, company, user, await run_of(session, company, user), "pain001")
    assert (result["ok"], result["code"], result["details"]["fields"]) == (False, "SWEDBANK_IDS_MISSING", ["swedbank_corporate_pay_id"])

  async def test_maps_the_refusal_to_the_missing_bank_details_code(self) -> None:
    details = {"fields": ["swedbank_signer_id"], "message": SWEDBANK_IDS_MISSING_SV}
    assert salary_payment_file_refusal({"ok": False, "code": "SWEDBANK_IDS_MISSING", "format": "pain001", "details": details}) == {
      "code": "SALARY_RUN_PAYMENT_FILE_MISSING_BANK_DETAILS",
      "reason": "SWEDBANK_IDS_MISSING",
      "details": {"format": "pain001", "problem": "swedbank_ids_missing", **details},
    }

  async def test_writes_swedbank_s_form_its_ids_the_day_before_payday_and_both_towns(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company, settings=self.SETTINGS)
    run_id = await run_of(session, company, user)
    await on_run(session, company, user, run_id, {**ANNA, "city": "Arboga"})
    result = await build(session, company, user, run_id, "pain001")
    assert result["ok"] is True
    assert "<Othr><Id>260637712ORI0003</Id><SchmeNm><Cd>BANK</Cd></SchmeNm></Othr>" in result["content"]
    assert "<Othr><Id>260637712CPO0001</Id><SchmeNm><Cd>BANK</Cd></SchmeNm></Othr>" in result["content"]
    assert "<TwnNm>Uppsala</TwnNm>" in result["content"]
    assert "<TwnNm>Arboga</TwnNm>" in result["content"]
    # Payday Friday 24 April: Swedbank debits Thursday.
    assert "<ReqdExctnDt>2026-04-23</ReqdExctnDt>" in result["content"]
    # The run, the result and the archive keep payday.
    assert result["paymentDate"] == "2026-04-24"
    assert str((await row(session, "salary_payment_files", result["paymentFileId"]))["payment_date"]) == "2026-04-24"

  async def test_leaves_every_other_bank_as_before(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company, settings={**self.SETTINGS, "bic": "HANDSESS"})
    run_id = await run_of(session, company, user)
    await on_run(session, company, user, run_id, {**ANNA, "city": "Arboga"})
    result = await build(session, company, user, run_id, "pain001")
    assert result["ok"] is True
    assert "<ReqdExctnDt>2026-04-24</ReqdExctnDt>" in result["content"]
    assert "ORI0003" not in result["content"]
    assert "<PstlAdr>" not in result["content"]
    assert "<Othr><Id>5560000000</Id></Othr>" in result["content"]


class TestTheSenderAPain001Names:
  async def pain001(self, session: AsyncSession, company: UUID, user: User, org_number: str | None, settings_org_number: str | None) -> dict[str, Any]:
    await set_company(session, company, org_number=org_number, settings={"org_number": settings_org_number})
    run_id = await run_of(session, company, user)
    await on_run(session, company, user, run_id, ANNA)
    result = await build(session, company, user, run_id, "pain001")
    assert result["ok"] is True
    return result

  async def test_reads_a_number_held_in_settings_alone_as_ten_digits(self, session: AsyncSession, user: User, company: UUID) -> None:
    result = await self.pain001(session, company, user, None, "165566778899")
    assert "<Id>5566778899</Id>" in result["content"]
    assert "-5566778899-2026-04</MsgId>" in result["content"]
    assert result["payer"]["orgNumber"] == "556677-8899"

  async def test_keeps_the_id_a_12_digit_company_row_has_always_given(self, session: AsyncSession, user: User, company: UUID) -> None:
    result = await self.pain001(session, company, user, "165566778899", "5566778899")
    assert "-165566778899-2026-04</MsgId>" in result["content"]
    assert "<Id>5566778899</Id>" in result["content"]

  async def test_never_writes_a_missing_number_into_the_message_id(self, session: AsyncSession, user: User, company: UUID) -> None:
    result = await self.pain001(session, company, user, None, None)
    assert "None" not in result["content"]


def ids(xml: str) -> dict[str, list[str]]:
  return {tag: re.findall(f"<{tag}>([^<]+)</{tag}>", xml) for tag in ("MsgId", "PmtInfId", "InstrId", "EndToEndId")}


class TestPaymentFileVersions:
  """crm#1219: a corrected file for a run whose first file already reached the bank needs new ids, or the bank refuses it as
  a duplicate. Only with the person's confirmation that the earlier file was not approved."""

  CONFIRMED: dict[str, Any] = {"new_version": True, "confirm_previous_not_approved": True}

  async def anna_run(self, session: AsyncSession, company: UUID, user: User) -> UUID:
    await set_company(session, company)
    run_id = await run_of(session, company, user)
    await on_run(session, company, user, run_id, ANNA)
    return run_id

  @pytest.mark.parametrize("confirmation", [{}, {"confirm_previous_not_approved": False}])
  async def test_refuses_a_new_version_without_the_confirmation_before_reading_anything(
    self, session: AsyncSession, user: User, company: UUID, confirmation: dict[str, Any]
  ) -> None:
    # The run does not exist: a read would answer RUN_NOT_FOUND.
    result = await build(session, company, user, uuid4(), "pain001", new_version=True, **confirmation)
    assert (result["ok"], result["code"]) == (False, "NEW_VERSION_UNCONFIRMED")
    assert salary_payment_file_refusal(result) == {"code": "SALARY_RUN_PAYMENT_FILE_NEW_VERSION_UNCONFIRMED"}

  async def test_v1_to_v2_new_ids_archived_with_the_version_and_the_confirmation(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await self.anna_run(session, company, user)
    v1 = await build(session, company, user, run_id, "pain001")
    v2 = await build(session, company, user, run_id, "pain001", **self.CONFIRMED)
    assert (v1["ok"], v1["version"]) == (True, 1)
    assert (v2["ok"], v2["version"], v2["filename"]) == (True, 2, "pain001_lon_2026-04_v2.xml")

    first, second = ids(v1["content"]), ids(v2["content"])
    assert "-V" not in first["MsgId"][0]
    assert second == {
      "MsgId": ["LON-5560000000-2026-04-V2"],
      "PmtInfId": ["LON-5560000000-2026-04-V2-PMT"],
      "InstrId": ["LON-5560000000-2026-04-V2-TX0001"],
      "EndToEndId": ["LON-5560000000-2026-04-V2-TX0001"],
    }
    for tag, values in second.items():
      assert values != first[tag]
    # The banklista names each payment by the id the file carries.
    assert [p["reference"] for p in v2["payees"]] == second["EndToEndId"]

    archived_v1 = await row(session, "salary_payment_files", v1["paymentFileId"])
    assert (archived_v1["version"], archived_v1["previous_not_approved_confirmed"]) == (1, False)
    # The audit: who, when, which version, and that the confirmation was given.
    archived_v2 = await row(session, "salary_payment_files", v2["paymentFileId"])
    assert (archived_v2["version"], archived_v2["previous_not_approved_confirmed"]) == (2, True)
    assert (archived_v2["user_id"], archived_v2["filename"], archived_v2["content"]) == (user.id, "pain001_lon_2026-04_v2.xml", v2["content"])
    assert archived_v2["generated_at"] == (await stamp(session, run_id))[1]
    # The archive trigger raised the run, so the next download is version 2 again.
    assert (await row(session, "salary_runs", run_id))["payment_file_version"] == 2

  async def test_the_default_download_returns_the_latest_version_without_a_new_confirmation(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await self.anna_run(session, company, user)
    # A run starts at version 1; each confirmed file raises it.
    for _ in range(2):
      assert (await build(session, company, user, run_id, "pain001", **self.CONFIRMED))["ok"] is True
    result = await build(session, company, user, run_id, "pain001")
    assert (result["ok"], result["version"]) == (True, 3)
    assert ids(result["content"])["MsgId"] == ["LON-5560000000-2026-04-V3"]
    file_row = await row(session, "salary_payment_files", result["paymentFileId"])
    assert (file_row["version"], file_row["previous_not_approved_confirmed"]) == (3, False)

  async def test_a_dry_run_previews_the_next_version_without_archiving_or_stamping(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await self.anna_run(session, company, user)
    result = await build(session, company, user, run_id, "pain001", dry_run=True, **self.CONFIRMED)
    assert (result["ok"], result["version"], result["paymentFileId"]) == (True, 2, None)
    assert await archived(session, run_id) == 0
    assert await stamp(session, run_id) == (None, None)

  async def test_refuses_a_new_version_of_a_bankgirot_lb_file(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await self.anna_run(session, company, user)
    result = await build(session, company, user, run_id, "bg_lb", **self.CONFIRMED)
    assert (result["ok"], result["code"], result["format"]) == (False, "NEW_VERSION_UNSUPPORTED", "bg_lb")

  async def test_keeps_the_period_and_the_version_in_every_id_up_to_version_99_within_max35text(self) -> None:
    for version in (2, 9, 10, 99):
      message_id = salary_payment_message_id("ACCOUNTED", "5590000000", "2026-10", version)
      assert message_id == f"LON-5590000000-2026-10-V{version}"
      assert len(f"{message_id}-TX0001") <= 35
    assert salary_payment_message_id("ACCOUNTED", "5590000000", "2026-10", 1) == "ACCOUNTED-5590000000-2026-10"


def debtor_iban(xml: str) -> str:
  match = re.search(r"<DbtrAcct>[\s\S]*?<IBAN>([^<]+)</IBAN>", xml)
  assert match is not None
  return match[1]


class TestTheAccountTheFilePaysFrom:
  """crm#1483: the file paid from the savings account while the verifikat credited 1930. It pays from the account the salary
  verifikat credits."""

  # 1930's IBAN as the bank reports it: the account the books say the net pay leaves.
  IBAN_1930 = "SE4550000000058398257466"
  # The savings account 1931: the IBAN SEK invoices print, so the one company_settings mirrors.
  IBAN_1931 = "SE7150000000058391234567"

  async def accounts(self, session: AsyncSession, company: UUID, user: User, *, connected: bool = True) -> tuple[UUID, UUID]:
    """1930 (primary, "Företagskonto") and the savings account 1931, both at SEB. Unconnected: 1930 has no IBAN."""
    await set_company(session, company, settings={"iban": self.IBAN_1931, "bic": "ESSESESS"})
    connection = await insert_row(
      session, "bank_connections", {"user_id": user.id, "company_id": company, "bank_name": "SEB", "bic": "ESSESESS", "status": "active"}
    )
    own = {"bank_connection_id": connection, "iban": self.IBAN_1930} if connected else {}
    await session.execute(text("DELETE FROM cash_accounts WHERE company_id = :c"), {"c": company})
    primary = await insert_cash_account(session, company, name="Företagskonto", **own)
    savings = await insert_cash_account(
      session,
      company,
      name="Sparkonto",
      ledger_account="1931",
      is_primary=False,
      bank_connection_id=connection,
      iban=self.IBAN_1931,
      payee_iban=self.IBAN_1931,
      invoice_payee=True,
    )
    return primary, savings

  async def test_pays_from_the_primary_the_verifikat_credits_not_the_savings_account_invoices_print(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    primary, _ = await self.accounts(session, company, user)
    run_id = await run_of(session, company, user)
    await on_run(session, company, user, run_id, ANNA)
    result = await build(session, company, user, run_id, "pain001")
    assert result["ok"] is True
    assert debtor_iban(result["content"]) == self.IBAN_1930
    assert self.IBAN_1931 not in result["content"]
    assert result["payer"]["account"] == self.IBAN_1930
    assert result["payer"]["cashAccount"] == {"cash_account_id": str(primary), "name": "Företagskonto", "ledger_account": "1930", "iban_last4": "7466"}
    # The bank connection names the bank: nothing was guessed.
    assert not any("härleddes" in w for w in result["warnings"])

  async def test_pays_a_booked_run_from_the_account_its_verifikat_credits_though_the_primary_changed_since(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    # Booked while the savings account was primary: the verifikat credits 1931. 1930 is primary today. The file must
    # follow the books.
    _, savings = await self.accounts(session, company, user)
    run_id = await run_of(session, company, user)
    await on_run(session, company, user, run_id, ANNA)
    entry_id = await salary_entry(
      session,
      company,
      user.id,
      run_id,
      [("7210", 26000, 0), ("2710", 0, 6000), ("1931", 0, 20000)],
      description="Lön 2026-04",
      voucher_series="K",
      voucher_number=12,
      line_descriptions=["Lön 2026-04: Löner", "Lön 2026-04: Personalskatt", "Lön 2026-04: Nettolön"],
    )
    await session.execute(text("UPDATE salary_runs SET status = 'booked', salary_entry_id = :e WHERE id = :r"), {"e": entry_id, "r": run_id})
    result = await build(session, company, user, run_id, "pain001")
    assert result["ok"] is True
    assert debtor_iban(result["content"]) == self.IBAN_1931
    assert (result["payer"]["cashAccount"]["cash_account_id"], result["payer"]["cashAccount"]["ledger_account"]) == (str(savings), "1931")

  async def test_keeps_the_settings_iban_for_a_company_whose_only_bank_account_has_none(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company, settings={"bic": "HANDSESS"})
    run_id = await run_of(session, company, user)
    await on_run(session, company, user, run_id, ANNA)
    result = await build(session, company, user, run_id, "pain001")
    assert result["ok"] is True
    assert debtor_iban(result["content"]) == SETTINGS["iban"]
    # The BIC saved beside that IBAN: no lookup warning.
    assert "<BIC>HANDSESS</BIC>" in result["content"]
    assert not any("härleddes" in w for w in result["warnings"])

  async def test_refuses_naming_the_account_when_the_primary_has_no_iban_and_the_company_has_other_accounts(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    primary, _ = await self.accounts(session, company, user, connected=False)
    # An empty roster: the account is judged before the employees are read.
    result = await build(session, company, user, await run_of(session, company, user), "pain001")
    account = {"cash_account_id": str(primary), "name": "Företagskonto", "ledger_account": "1930", "iban_last4": None}
    assert (result["ok"], result["code"], result["details"]["field"], result["details"]["account"]) == (False, "IBAN_MISSING", "iban", account)
    assert result["details"]["message"] == (
      "Betalfilen betalar från Företagskonto (1930), men kontot saknar IBAN. Fyll i kontots IBAN under Inställningar → Fakturor, Bankkonton för kundfakturor."
    )
    # v1, MCP and the bank list carry the account in the refusal details.
    refusal = salary_payment_file_refusal(result)
    assert refusal is not None
    assert (refusal["code"], refusal["reason"]) == ("SALARY_RUN_PAYMENT_FILE_MISSING_BANK_DETAILS", "IBAN_MISSING")
    assert (refusal["details"]["problem"], refusal["details"]["account"]) == ("iban_missing", account)

  async def test_maps_a_failed_account_read_to_db_error_at_the_account_stage(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company)
    run_id = await run_of(session, company, user)
    await rename_table(session, "cash_accounts")
    result = await build(session, company, user, run_id, "pain001")
    assert (result["ok"], result["code"], result["stage"]) == (False, "DB_ERROR", "account")


BERTIL: dict[str, Any] = {"first_name": "Bertil", "last_name": "B", "clearing_number": "6000", "bank_account_number": "7654321", "specification_number": 2}
CECILIA: dict[str, Any] = {"first_name": "Cecilia", "last_name": "C", "clearing_number": "6000", "bank_account_number": "1112223", "specification_number": 3}


class TestCorrectionRun:
  async def original(self, session: AsyncSession, company: UUID, user: User, *paid: tuple[dict[str, Any], float]) -> tuple[UUID, list[str]]:
    """The corrected run and what it paid: (run, employee ids)."""
    await set_company(session, company)
    run_id = await run_of(session, company, user, status="corrected")
    return run_id, [await on_run(session, company, user, run_id, employee, net=net) for employee, net in paid]

  async def correction(self, session: AsyncSession, company: UUID, user: User, original: UUID, nets: dict[str, float]) -> UUID:
    run_id = await run_of(session, company, user, is_correction=True, corrects_run_id=original)
    for employee_id, net in nets.items():
      await insert_run_employee(session, company, run_id, UUID(employee_id), net_salary=net, tax_withheld=6000)
    return run_id

  async def test_writes_only_the_difference_and_names_the_overpaid(self, session: AsyncSession, user: User, company: UUID) -> None:
    original, (anna, bertil, cecilia) = await self.original(session, company, user, (ANNA, 20000), (BERTIL, 18000), (CECILIA, 12000))
    # Anna up 1 500, Bertil down 250, Cecilia unchanged, Dora new.
    run_id = await self.correction(session, company, user, original, {anna: 21500, bertil: 17750, cecilia: 12000})
    await on_run(session, company, user, run_id, {**ANNA, "first_name": "Dora", "last_name": "D", "specification_number": 4}, net=9000)

    result = await build(session, company, user, run_id, "pain001")

    assert result["ok"] is True
    assert [(p["name"], p["amount"]) for p in result["payees"]] == [("Anna A", 1500), ("Dora D", 9000)]
    assert (result["totalAmount"], result["employeeCount"]) == (10500, 2)
    assert '<InstdAmt Ccy="SEK">1500.00</InstdAmt>' in result["content"]
    assert '<InstdAmt Ccy="SEK">21500.00</InstdAmt>' not in result["content"]
    assert result["correction"] == {"correctsRunId": str(original), "overpaid": [{"employee_id": bertil, "name": "Bertil B", "amount": 250}]}
    assert "Rättelse: endast skillnaden mot den tidigare körningen betalas ut." in result["warnings"]
    assert "1 anställd(a) utan skillnad mot den tidigare körningen ingår inte i filen." in result["warnings"]
    assert any(w.startswith("Enligt rättelsen har Bertil B (") and "för mycket" in w for w in result["warnings"])
    # The archived row carries the file's own figures: the difference.
    file_row = await row(session, "salary_payment_files", result["paymentFileId"])
    assert (file_row["employee_count"], file_row["total_amount"]) == (2, 10500)

  async def test_makes_no_file_when_the_correction_raises_nobody_and_names_the_overpaid(self, session: AsyncSession, user: User, company: UUID) -> None:
    original, (anna, bertil) = await self.original(session, company, user, (ANNA, 20000), (BERTIL, 18000))
    run_id = await self.correction(session, company, user, original, {anna: 19000})
    result = await build(session, company, user, run_id, "bg_lb")
    correction = {
      "corrects_run_id": str(original),
      "overpaid": [
        {"employee_id": anna, "name": "Anna A", "amount": 1000},
        # Removed from the correction: everything paid before.
        {"employee_id": bertil, "name": "Bertil B", "amount": 18000},
      ],
    }
    assert result == {"ok": False, "code": "NOTHING_TO_PAY", "format": "bg_lb", "details": {"correction": correction}}
    assert await archived(session, run_id) == 0
    assert await stamp(session, run_id) == (None, None)
    assert salary_payment_file_refusal(result) == {
      "code": "SALARY_RUN_PAYMENT_FILE_NOTHING_TO_PAY",
      "details": {"format": "bg_lb", "correction": correction},
    }

  async def test_refuses_with_db_error_when_the_corrected_run_cannot_be_read_never_paying_the_full_net(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    # The corrected run is another company's, so this company's read finds nothing.
    foreign = await insert_run(session, await make_company(session, user, active=False), user.id, period_month=4, status="corrected")
    await set_company(session, company)
    run_id = await run_of(session, company, user, is_correction=True, corrects_run_id=foreign)
    await on_run(session, company, user, run_id, ANNA)
    result = await build(session, company, user, run_id, "pain001")
    assert (result["ok"], result["code"], result["stage"]) == (False, "DB_ERROR", "correction")
    assert await archived(session, run_id) == 0

  async def test_leaves_an_ordinary_run_without_a_correction(self, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company)
    run_id = await run_of(session, company, user)
    await on_run(session, company, user, run_id, ANNA)
    result = await build(session, company, user, run_id, "pain001")
    assert (result["ok"], result["correction"], result["totalAmount"]) == (True, None, 20000)
