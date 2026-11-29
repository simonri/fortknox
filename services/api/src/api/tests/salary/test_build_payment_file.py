"""Port of src/lib/salary/payment/__tests__/build-payment-file.test.ts (22 cases): buildSalaryPaymentFile, the shared
loader and precondition gate behind the dashboard payment-file downloads, the bank list and the v1 endpoint.

The TS queued the builder's reads and asserted the query order and the insert/update calls; here the run, company,
settings and roster are real rows, the generators are real, and each case asserts what the database holds afterwards
(the archived salary_payment_files row, the run's payment_file_format stamp). A missing companies row is an empty
temporary `companies` table shadowing the real one for the builder's unqualified read. The TS's generator throw came
from a payment date the queued mock carried as '24/4 2026'; a DATE column cannot hold that, so the real throw here is
an LB payee whose specification number is past the five digits an utbetalningsnummer holds (the generator's
own refusal).
"""

import hashlib
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.accounts.ops import sqlstate
from api.models.user import User
from api.salary.payment.build_payment_file import SALARY_PAYMENT_FILE_ALLOWED_STATUSES, build_salary_payment_file
from api.tests.salary.conftest import count, insert_employee, insert_run, insert_run_employee, refuse, rename_table, row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SETTINGS: dict[str, Any] = {
  "company_name": "Bolaget AB",
  "iban": "SE4550000000058398257466",
  "bic": None,
  "clearing_number": "6000",
  "bank_name": None,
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


async def set_company(session: AsyncSession, company: UUID, *, name: str = "Onboarding Name AB", settings: dict[str, Any] | None = None) -> None:
  await session.execute(text("UPDATE companies SET name = :n, org_number = '556000-0000' WHERE id = :c"), {"n": name, "c": company})
  values = {**SETTINGS, **(settings or {})}
  assignments = ", ".join(f"{k} = :{k}" for k in values)
  await session.execute(text(f"UPDATE company_settings SET {assignments} WHERE company_id = :c"), {**values, "c": company})


async def run_of(session: AsyncSession, company: UUID, user: User, *, status: str = "approved") -> UUID:
  return await insert_run(session, company, user.id, period_month=4, payment_date="2026-04-24", status=status)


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


async def build(session: AsyncSession, company: UUID, user: User, run_id: UUID | str, file_format: str | None = None, dry_run: bool = False) -> dict[str, Any]:
  return await build_salary_payment_file(session, company_id=company, run_id=str(run_id), user_id=user.id, file_format=file_format, dry_run=dry_run)  # type: ignore[arg-type]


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
    # BIC derived from the clearing (Handelsbanken) since none is saved.
    assert "<BIC>HANDSESS</BIC>" in result["content"]
    assert any("HANDSESS" in w for w in result["warnings"])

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

  async def test_requires_iban_then_a_saved_or_derivable_bic_for_pain001(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await run_of(session, company, user)
    await set_company(session, company, settings={"iban": "  "})
    no_iban = await build(session, company, user, run_id, "pain001")
    assert (no_iban["code"], no_iban["details"]) == ("IBAN_MISSING", {"field": "iban"})

    await set_company(session, company, settings={"bic": None, "clearing_number": None, "bank_name": "Okänd Bank"})
    assert (await build(session, company, user, run_id, "pain001"))["code"] == "BIC_MISSING"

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
