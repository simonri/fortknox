"""Port of src/lib/import/__tests__/sie-class9-provider-year.pg.test.ts (#3312): the provider retry of a Fortnox year with
class 9 amounts, for a company whose earlier year left what the provider step used to leave behind, stored 9xxx to 9xxx
mappings and the 9xxx rows in the chart. The class check refused the year at admission. It must complete with every
verifikat balanced, nothing posted on class 9, and the stored mappings moved to 2999, so that the next fetch starts there.

The job runs on MAPPINGS; that GET /sie-data decides on them from what the earlier year left waits for the suggestions."""

from typing import Any
from unittest.mock import AsyncMock

import pytest
from api.accounts.bas_reference import BAS_REFERENCE
from api.sie import service
from api.sie.account_mapper import is_system_account
from api.tests.bookkeeping.sie_jobs import SieJob
from api.tests.import_export.sie_files import mapping
from api.tests.import_export.sie_job_kit import add_account, prepared_job, rows, run, submitted_job
from api.tests.import_export.test_sie_class9_every_entry import FY2025, FY2026
from api.tests.ledger.owner_fakes import fake_if_stubbed
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CLASS_9 = ("9000", "9010", "9999")
MAPPINGS = [
  *(mapping(number, number) for number in ("1930", "2099", "3001")),
  *(mapping(number, "2999", matchType="class") for number in CLASS_9),
]


async def leave_the_earlier_year(job: SieJob) -> None:
  """What the import of 2025 left: its chart, class 9 included (#2605), and every mapping it ran with, 9xxx onto itself."""
  await add_account(job, "2099", "Årets resultat", "equity", 2, "credit")
  for number in CLASS_9:
    await add_account(job, number, f"Konto {number}", "expense", 9, "debit")
  for number in ("1930", "2099", "3001", *CLASS_9):
    await job.session.execute(
      text("""INSERT INTO sie_account_mappings (company_id, user_id, source_account, source_name, target_account, confidence, match_type)
              VALUES (:c, :u, :n, :n, :n, 1, 'exact')"""),
      {"c": job.s.company_id, "u": job.s.user_id, "n": number},
    )


async def of_company(job: SieJob, statement: str) -> list[dict[str, Any]]:
  return await rows(job.session, statement, c=job.s.company_id)


async def test_completes_with_class_9_amounts_on_2999_and_every_verifikat_balanced(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, service, "sweep_bank_rows_after_sie_import", AsyncMock(return_value=None))
  job = await submitted_job(session, FY2026, MAPPINGS, updateAccountNames=True, markImportedNoDocRequired=False, onExistingPeriod="block")
  await leave_the_earlier_year(job)
  await prepared_job(job)
  finished = await run(job)
  assert (finished["error_message"], finished["job_state"]) == (None, "completed")
  # The IB entry and the three source verifikat; nothing skipped.
  assert finished["job_result"]["journalEntriesCreated"] == 4
  assert finished["job_result"]["details"]["skippedVouchers"]["total"] == 0

  lines = "FROM journal_entries e JOIN journal_entry_lines l ON l.journal_entry_id = e.id WHERE e.company_id = :c"
  entries = await of_company(job, f"SELECT sum(l.debit_amount) AS debit, sum(l.credit_amount) AS credit {lines} GROUP BY e.id")
  assert len(entries) == 4
  assert all(entry["debit"] == entry["credit"] > 0 for entry in entries)
  # The OBS amount keeps its counterpart on 2999, where the pairs of internal hours net to zero.
  net = await of_company(job, f"SELECT l.account_number, sum(l.debit_amount - l.credit_amount) AS net {lines} GROUP BY l.account_number")
  assert {line["account_number"]: line["net"] for line in net} == {"1930": 4000, "2099": -1000, "3001": -2500, "2999": -500}

  stored = await of_company(
    job,
    "SELECT source_account, target_account, match_type FROM sie_account_mappings WHERE company_id = :c AND source_account LIKE '9%' ORDER BY source_account",
  )
  assert stored == [{"source_account": number, "target_account": "2999", "match_type": "class"} for number in CLASS_9]


@pytest.mark.needs_stub("api.sie.service.suggest_sie_mappings")
async def test_the_fetch_decides_on_these_mappings_from_what_the_earlier_year_left(session: AsyncSession) -> None:
  job = await submitted_job(session, FY2026, MAPPINGS)
  await leave_the_earlier_year(job)
  stored = await of_company(job, "SELECT * FROM sie_account_mappings WHERE company_id = :c")
  chart = await of_company(job, "SELECT account_number, account_name FROM chart_of_accounts WHERE company_id = :c ORDER BY account_number")
  own = {account["account_number"] for account in chart}
  targets = [*chart, *(account for account in BAS_REFERENCE if account["account_number"] not in own)]
  merged = service.merge_parsed_sie_files([service.parse_sie_file(FY2025), service.parse_sie_file(FY2026)])
  offered = [account for account in merged["accounts"] if not is_system_account(account["number"])]
  decided = service.suggest_sie_mappings(merged, targets, stored, offered)["mappings"]
  # Every source has a target, so the onboarding step has none left to resolve or create.
  assert {row["sourceAccount"]: row["targetAccount"] for row in decided} == {row["sourceAccount"]: row["targetAccount"] for row in MAPPINGS}
  assert {row["matchType"] for row in decided if row["sourceAccount"] in CLASS_9} == {"class"}
