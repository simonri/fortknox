"""Port of tests/pg/sie-import-result-transfer.pg.test.ts (5 cases): two consecutive years imported from SIE files, one on top
of the other, through the real doors (submit_sie_job, run_sie_worker).

The second year opens on the first year's closing balance, with the first year's result still on 2099. The second file's #IB
has already moved it, onto 2091 or onto 2098 as BAS has it. The import books that move as the year-end's omföring, dated the
year's first day, and says so in its result, so the close has no carry left to block on. When anything else differs from the
file nothing is booked and the result warns. A completion retried after the omföring, and the year imported again after an
undo, book none twice; a storno in the same year takes it away, and the next import books it again.

The TS's PostgREST shim and in-memory Storage have no counterpart: the doors and the worker run on a session whose commits and
rollbacks end savepoints of the test's transaction."""

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.engine import reverse_entry
from api.bookkeeping.journal_rpc import detect_voucher_gaps
from api.bookkeeping.prior_result import prior_result_carry
from api.reports.opening_balances import get_opening_balances
from api.settings import settings
from api.sie.import_jobs import request_sie_job_action
from api.sie.job_submission import submit_sie_job
from api.sie.job_worker import run_sie_worker
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.import_export.sie_files import mapping
from api.tests.import_export.sie_job_kit import row, rows
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CHART = {
  "1930": "Företagskonto",
  "2081": "Aktiekapital",
  "2091": "Balanserad vinst eller förlust",
  "2098": "Vinst eller förlust från föregående år",
  "2099": "Årets resultat",
  "3001": "Försäljning tjänster",
  "6570": "Bankkostnader",
  "8999": "Årets resultat",
}
MAPPINGS = [{**mapping(account, account), "sourceName": name, "targetName": name} for account, name in CHART.items()]
OPTIONS = {
  "createFiscalPeriod": True,
  "importOpeningBalances": True,
  "importTransactions": True,
  "updateAccountNames": True,
  "markImportedNoDocRequired": True,
  "onExistingPeriod": "block",
}


def sie_file(year: int, *body: str) -> str:
  return "\n".join(
    [
      "#FLAGGA 0",
      '#PROGRAM "Historikprogrammet" 1.0',
      f"#GEN {year + 1}0115",
      "#SIETYP 4",
      '#FNAMN "Resultat AB"',
      f"#RAR 0 {year}0101 {year}1231",
      *([f"#RAR -1 {year - 1}0101 {year - 1}1231"] if year > 2025 else []),
      *(f'#KONTO {account} "{name}"' for account, name in CHART.items()),
      *body,
      "",
    ]
  )


def ver(number: int, day: str, description: str, debit: str, credit: str, amount: str) -> list[str]:
  return [f'#VER A {number} {day} "{description}"', "{", f"#TRANS {debit} {{}} {amount}", f"#TRANS {credit} {{}} -{amount}", "}"]


# The first year: a profit of 11 850, its result left on the result accounts (no resultatavslut verifikat).
PROFIT_2025 = sie_file(
  2025,
  "#IB 0 1930 25000.00",
  "#IB 0 2081 -25000.00",
  *ver(1, "20250310", "Kundbetalning", "1930", "3001", "12000.00"),
  *ver(2, "20250331", "Bankavgift", "6570", "1930", "150.00"),
  "#UB 0 1930 36850.00",
  "#UB 0 2081 -25000.00",
  "#RES 0 3001 -12000.00",
  "#RES 0 6570 150.00",
)


def next_2026(*opening: str) -> str:
  """The next year as a program writes it that moves last year's result in the #IB."""
  return sie_file(
    2026,
    *opening,
    "#UB -1 1930 36850.00",
    "#UB -1 2081 -25000.00",
    "#UB -1 2099 -11850.00",
    *ver(1, "20260205", "Kundbetalning", "1930", "3001", "8000.00"),
    "#RES 0 3001 -8000.00",
  )


ON_2091_2026 = next_2026("#IB 0 1930 36850.00", "#IB 0 2081 -25000.00", "#IB 0 2091 -11850.00", "#IB 0 2099 0.00")

# A loss of 3 000, closed onto 2099 by the old program's own resultatavslut verifikat.
LOSS_2025 = sie_file(
  2025,
  "#IB 0 1930 25000.00",
  "#IB 0 2081 -25000.00",
  *ver(1, "20250430", "Bankavgift", "6570", "1930", "3000.00"),
  *ver(2, "20251231", "Årets resultat", "2099", "8999", "3000.00"),
  "#UB 0 1930 22000.00",
  "#UB 0 2081 -25000.00",
  "#UB 0 2099 3000.00",
)
# The next year from a program that carries last year's result on 2098, as BAS has it.
ON_2098_2026 = sie_file(
  2026,
  "#IB 0 1930 22000.00",
  "#IB 0 2081 -25000.00",
  "#IB 0 2098 3000.00",
  "#UB -1 1930 22000.00",
  "#UB -1 2081 -25000.00",
  "#UB -1 2099 3000.00",
  *ver(1, "20260205", "Kundbetalning", "1930", "3001", "8000.00"),
)


def moved(to: str, amount: int) -> list[tuple[str, int, int]]:
  """The omföring's lines (account, debit, credit) for a profit moved off 2099."""
  return [("2099", amount, 0), (to, 0, amount)]


def notice_codes(result: dict[str, Any]) -> list[str]:
  return [notice["code"] for notice in result.get("notices") or []]


@dataclass
class Books:
  """The company, whose 2026 seed_company creates; the 2025 import creates its own."""

  session: AsyncSession
  s: Seeded

  async def submit(self, content: str, filename: str) -> str:
    """Queue the import as the doors do."""
    options = {**OPTIONS, "filename": filename}
    job = await run_with_actor(CommitActor(type="user"), lambda: submit_sie_job(self.session, self.s.company_id, self.s.user_id, content, MAPPINGS, options))
    await self.session.commit()
    return str(job["id"])

  async def work(self, import_id: str) -> dict[str, Any]:
    """Let the worker run the job to its end; the job after it."""
    await run_sie_worker(self.session, import_id=import_id, budget_ms=120_000)
    return await row(self.session, "SELECT id::text AS id, job_state, error_message, job_result FROM sie_imports WHERE id = :i", i=import_id)

  async def import_file(self, content: str, filename: str) -> dict[str, Any]:
    return await self.work(await self.submit(content, filename))

  async def undo(self, import_id: str) -> None:
    await run_with_actor(CommitActor(type="user"), lambda: request_sie_job_action(self.session, self.s.company_id, self.s.user_id, import_id, "undo"))
    await self.session.commit()
    assert (await self.work(import_id))["job_state"] == "undone"

  async def omforingar(self) -> list[dict[str, Any]]:
    """Every omföring of föregående års resultat in the company, with its lines."""
    found = await rows(
      self.session,
      """SELECT e.id::text AS id, e.voucher_series || e.voucher_number AS voucher, e.entry_date::text AS entry_date, e.description, e.status,
                e.committed_actor_type,
                (SELECT jsonb_agg(jsonb_build_array(l.account_number, l.debit_amount, l.credit_amount) ORDER BY l.debit_amount DESC)
                   FROM journal_entry_lines l WHERE l.journal_entry_id = e.id) AS lines
           FROM journal_entries e WHERE e.company_id = :c AND e.source_type = 'result_appropriation' ORDER BY e.voucher_series, e.voucher_number""",
      c=self.s.company_id,
    )
    return [{**entry, "lines": [tuple(line) for line in entry["lines"]]} for entry in found]

  async def period_2026(self) -> dict[str, Any]:
    return await row(
      self.session,
      """SELECT id::text AS id, period_start::text AS period_start, opening_balance_entry_id::text AS opening_balance_entry_id
           FROM fiscal_periods WHERE company_id = :c AND period_start = '2026-01-01'""",
      c=self.s.company_id,
    )

  async def balances_after_first_day(self) -> dict[str, Decimal]:
    """What 2026 holds per balance-sheet account once its first day is booked: the ingående balans the year opens on plus
    the verifikat dated that day. Debit-positive, as the file's #IB."""
    opening = await get_opening_balances(self.session, self.s.company_id, await self.period_2026())
    net = {account: sums["debit"] - sums["credit"] for account, sums in opening["balances"].items()}
    first_day = await rows(
      self.session,
      """SELECT l.account_number, sum(l.debit_amount - l.credit_amount) AS n
           FROM journal_entries e JOIN journal_entry_lines l ON l.journal_entry_id = e.id
          WHERE e.company_id = :c AND e.status = 'posted' AND e.entry_date = '2026-01-01' GROUP BY l.account_number""",
      c=self.s.company_id,
    )
    for line in first_day:
      net[line["account_number"]] = net.get(line["account_number"], Decimal(0)) + line["n"]
    return {account: amount for account, amount in net.items() if amount != 0}

  async def carry_left(self) -> Decimal:
    """What the year-end close of 2026 would find still carried from 2025 (its PRIOR_RESULT_NOT_DISPOSED check)."""
    carry = await prior_result_carry(self.session, self.s.company_id, await self.period_2026(), "aktiebolag")
    return carry.remaining if carry else Decimal(0)

  async def gaps(self) -> list[Any]:
    return [gap for series in "ABM" for gap in await detect_voucher_gaps(self.session, self.s.company_id, self.s.fiscal_period_id, series)]


@pytest_asyncio.fixture
async def books(worker_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Books:
  monkeypatch.setattr(settings, "SIE_IMPORT_JOBS", "true")
  monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
  company = await seed_company(worker_session)
  await worker_session.commit()
  return Books(worker_session, company)


async def test_books_the_omforing_onto_2091_on_the_first_day_and_leaves_the_close_nothing_to_block_on(books: Books) -> None:
  first = await books.import_file(PROFIT_2025, "historik-2025.se")
  assert (first["job_state"], first["error_message"]) == ("completed", None)
  # A first year books its own #IB: nothing to move, nothing said.
  assert "resultTransfer" not in (first["job_result"].get("details") or {})

  second = await books.import_file(ON_2091_2026, "historik-2026.se")
  assert (second["job_state"], second["error_message"]) == ("completed", None)

  [omforing] = await books.omforingar()
  assert omforing == {
    "id": omforing["id"],
    "voucher": omforing["voucher"],
    "entry_date": "2026-01-01",
    "status": "posted",
    "description": "Omföring av föregående års resultat (2099 → 2091)",
    # Booked for the one who submitted the import, as its own verifikat are.
    "committed_actor_type": "user",
    "lines": moved("2091", 11850),
  }

  result = second["job_result"]
  assert result["details"]["openingBalanceSkipped"] == "prior_activity"
  assert result["details"]["resultTransfer"] == {
    "entryId": omforing["id"],
    "voucher": omforing["voucher"],
    "date": "2026-01-01",
    "from": "2099",
    "to": "2091",
    "amount": 11850,
  }
  # The two accounts are explained, so nothing is left to reconcile.
  assert "openingBalanceDifferences" not in result["details"]
  assert "sie_result_transferred" in notice_codes(result)
  assert "sie_ib_differs_from_file" not in notice_codes(result)
  told = rf"Föregående års resultat, 11\s850,00\skr, är omfört från konto 2099 till 2091 med verifikation {omforing['voucher']} den 2026-01-01"
  assert any(re.match(told, warning) for warning in result["warnings"])

  # After the first day the books hold what the file's #IB states, account by account.
  assert await books.balances_after_first_day() == {"1930": 36850, "2081": -25000, "2091": -11850}
  # The close of 2026 finds no carry from 2025 to refuse on.
  assert await books.carry_left() == 0
  assert await books.gaps() == []


async def test_books_it_onto_2098_for_a_loss_the_earlier_year_closed_by_its_own_verifikat(books: Books) -> None:
  assert (await books.import_file(LOSS_2025, "forlust-2025.se"))["job_state"] == "completed"
  second = await books.import_file(ON_2098_2026, "forlust-2026.se")
  assert second["job_state"] == "completed"

  [omforing] = await books.omforingar()
  assert omforing["entry_date"] == "2026-01-01"
  assert omforing["description"] == "Omföring av föregående års resultat (2099 → 2098)"
  assert omforing["lines"] == [("2098", 3000, 0), ("2099", 0, 3000)]
  details = second["job_result"]["details"]
  assert (details["resultTransfer"]["from"], details["resultTransfer"]["to"], details["resultTransfer"]["amount"]) == ("2099", "2098", 3000)
  assert "openingBalanceDifferences" not in details
  assert await books.balances_after_first_day() == {"1930": 22000, "2081": -25000, "2098": 3000}
  assert await books.carry_left() == 0


async def test_books_nothing_when_another_account_differs_too_and_warns_as_before(books: Books) -> None:
  await books.import_file(PROFIT_2025, "historik-2025.se")
  # The old program revised the closing after the fact: 500 less in the bank, 500 less profit.
  revised = next_2026("#IB 0 1930 36350.00", "#IB 0 2081 -25000.00", "#IB 0 2091 -11350.00")
  second = await books.import_file(revised, "reviderad-2026.se")
  assert second["job_state"] == "completed"

  assert await books.omforingar() == []
  result = second["job_result"]
  assert "resultTransfer" not in result["details"]
  assert [difference["account"] for difference in result["details"]["openingBalanceDifferences"]] == ["1930", "2091", "2099"]
  # The books open on the file's own #UB -1, so the warning names the file's #IB as the side that is off.
  assert "sie_ib_file_differs_from_previous_year" in notice_codes(result)
  assert "sie_result_transferred" not in notice_codes(result)
  # The close still finds 2025's result on 2099.
  assert await books.carry_left() == 11850


async def test_books_none_twice_for_a_retried_completion_or_the_year_imported_again_after_an_undo(books: Books) -> None:
  session = books.session
  await books.import_file(PROFIT_2025, "historik-2025.se")

  # The completion is refused once the omföring is booked: the retry must find the omföring and book no second one.
  await session.execute(
    text("""CREATE FUNCTION pg_test_refuse_sie_completion() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
              IF NEW.job_state = 'completed' AND OLD.job_state IS DISTINCT FROM 'completed' THEN RAISE EXCEPTION 'pg-test: completion refused'; END IF;
              RETURN NEW; END; $$""")
  )
  await session.execute(
    text("CREATE TRIGGER pg_test_refuse_sie_completion BEFORE UPDATE ON sie_imports FOR EACH ROW EXECUTE FUNCTION pg_test_refuse_sie_completion()")
  )
  await session.commit()
  held = await books.import_file(ON_2091_2026, "historik-2026.se")
  await session.execute(text("DROP TRIGGER pg_test_refuse_sie_completion ON sie_imports"))
  await session.commit()
  assert held["job_state"] == "reconciling"
  [booked] = await books.omforingar()

  await session.execute(
    text("UPDATE sie_imports SET next_attempt_at = clock_timestamp() - interval '1 second' WHERE id = :i AND isfinite(next_attempt_at)"), {"i": held["id"]}
  )
  await session.commit()
  retried = await books.work(held["id"])
  assert retried["job_state"] == "completed"
  assert await books.omforingar() == [booked]
  details = retried["job_result"]["details"]
  assert (details["resultTransfer"]["entryId"], details["resultTransfer"]["voucher"]) == (booked["id"], booked["voucher"])
  assert "openingBalanceDifferences" not in details

  # Undo leaves the omföring, as it leaves the close's; the year imported again finds it and names it.
  await books.undo(held["id"])
  assert await books.omforingar() == [booked]

  again = await books.import_file(ON_2091_2026, "historik-2026.se")
  assert again["job_state"] == "completed"
  assert await books.omforingar() == [booked]
  transfer = again["job_result"]["details"]["resultTransfer"]
  assert (transfer["entryId"], transfer["to"], transfer["amount"]) == (booked["id"], "2091", 11850)
  assert "sie_ib_differs_from_file" not in notice_codes(again["job_result"])
  assert await books.carry_left() == 0
  assert await books.gaps() == []


async def test_books_it_again_after_a_storno_in_the_same_year_took_it_away(books: Books) -> None:
  session, s = books.session, books.s
  await books.import_file(PROFIT_2025, "historik-2025.se")
  imported = await books.import_file(ON_2091_2026, "historik-2026.se")
  [first] = await books.omforingar()

  # A storno dated in the same year marks the omföring reversed: it moves nothing any more, so it is neither named nor counted.
  await run_with_actor(CommitActor(type="user"), lambda: reverse_entry(session, s.company_id, s.user_id, first["id"], "2026-06-30"))
  await session.commit()
  await books.undo(imported["id"])

  again = await books.import_file(ON_2091_2026, "historik-2026.se")
  assert again["job_state"] == "completed"
  [reversed_entry, fresh] = await books.omforingar()
  assert (reversed_entry["id"], reversed_entry["status"]) == (first["id"], "reversed")
  assert (fresh["status"], fresh["entry_date"], fresh["lines"]) == ("posted", "2026-01-01", moved("2091", 11850))
  transfer = again["job_result"]["details"]["resultTransfer"]
  assert (transfer["entryId"], transfer["to"], transfer["amount"]) == (fresh["id"], "2091", 11850)
  assert await books.carry_left() == 0
