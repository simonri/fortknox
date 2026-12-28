"""A finished year that came in as an SIE balance file (src/lib/bokslut/arsredovisning/__tests__/balance-file-year.test.ts), the
imports read from Postgres."""

import hashlib
from collections.abc import Callable
from dataclasses import replace
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.annual_report.balance_file_year import (
  BalanceFileRefusal,
  BalanceFileYearFailed,
  BalanceFileYearNotUsed,
  BalanceFileYearRead,
  BalanceFileYearReading,
  BooksYear,
  balance_file_year_trial_balance,
  holds_only_opening_balances,
  load_balance_file_years,
)
from api.annual_report.ixbrl.k2_mapper import map_trial_balances_to_k2
from api.annual_report.trial_balance import TrialBalancePair, net
from api.models.import_export import SieImport
from api.tests.annual_report import sie_files
from api.tests.annual_report.trial_balance_years import CURRENT
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, seed_company
from sqlalchemy.ext.asyncio import AsyncSession

HEAD = ["#FLAGGA 0", '#PROGRAM "Fortnox" 3.0', "#SIETYP 4", '#FNAMN "Testbolaget AB"', "#RAR 0 20240101 20241231"]
IB = ["#IB 0 1910 85000.00", "#IB 0 2081 -25000.00", "#IB 0 2091 -60000.00"]
UB = ["#UB 0 1910 185000.00", "#UB 0 2081 -25000.00", "#UB 0 2091 -60000.00", "#UB 0 2440 -60000.00"]
RES = ["#RES 0 3010 -100000.00", "#RES 0 5010 60000.00"]
ACCOUNT_MAP = {"1910": "1930"} | {account: account for account in ("2081", "2091", "2099", "2440", "3010", "5010", "8999")}
START, END = "2024-01-01", "2024-12-31"


def file(*lines: list[str]) -> str:
  return "\n".join([*HEAD, '#KONTO 1910 "Bank"', '#KONTO 3010 "Försäljning"', *(line for group in lines for line in group)])


def ib_row(account: str, name: str, debit: int, credit: int, period_debit: int = 0) -> dict[str, Any]:
  return {
    "account_number": account,
    "account_name": name,
    "account_class": int(account[0]),
    "opening_debit": debit,
    "opening_credit": credit,
    "period_debit": period_debit,
    "period_credit": 0,
    "closing_debit": debit,
    "closing_credit": credit,
  }


BOOKS = [ib_row("1930", "Företagskonto", 85_000, 0), ib_row("2081", "Aktiekapital", 0, 25_000), ib_row("2091", "Balanserad vinst", 0, 60_000)]
# The file opens 60 000 kr off (no 2091); the import booked the difference on 2099.
UNBALANCED = file(IB[:2], [UB[0], UB[1], UB[3]], RES)
UNBALANCED_BOOKS = [*BOOKS[:2], ib_row("2099", "Årets resultat", 0, 60_000)]


@pytest.fixture(autouse=True)
def parser(monkeypatch: pytest.MonkeyPatch) -> None:
  for name in ("parse_sie_file", "get_effective_opening_balances", "apply_sie_fiscal_year"):
    monkeypatch.setattr(f"api.sie.service.{name}", getattr(sie_files, name))


def read(content: str, books: list[dict[str, Any]] = BOOKS, difference_account: str | None = None) -> TrialBalancePair:
  return balance_file_year_trial_balance(sie_files.parse_sie_file(content), ACCOUNT_MAP, BooksYear("fp0", START, END, books), difference_account)


def refusal(content: str, books: list[dict[str, Any]] = BOOKS) -> str:
  with pytest.raises(BalanceFileRefusal) as refused:
    read(content, books)
  return str(refused.value)


def closing(pair: TrialBalancePair, account: str) -> Any:
  return next(net(row, "closing") for row in pair.full if row["account_number"] == account)


class TestHoldsOnlyOpeningBalances:
  def test_is_true_for_a_year_without_activity_false_for_one_with(self) -> None:
    assert holds_only_opening_balances(BOOKS)
    assert holds_only_opening_balances([])
    assert not holds_only_opening_balances([*BOOKS, ib_row("1930", "Bank", 0, 0, period_debit=100)])


class TestBalanceFileYearTrialBalance:
  def test_opens_each_account_on_the_books_and_moves_it_as_the_file_says(self) -> None:
    pair = read(file(IB, UB, RES))
    rows = {row["account_number"]: row for row in pair.full}

    def fields(account: str, *keys: str) -> tuple[Any, ...]:
      return tuple(rows[account][key] for key in keys)

    # 1910 in the file is 1930 in these books, as the import mapped it.
    assert fields("1930", "account_name", "opening_debit", "period_debit", "closing_debit", "closing_credit") == ("Företagskonto", 85_000, 100_000, 185_000, 0)
    assert fields("2091", "opening_credit", "period_credit", "closing_credit") == (60_000, 0, 60_000)
    assert fields("2440", "account_class", "opening_credit", "period_credit") == (2, 0, 60_000)
    assert fields("3010", "account_name", "account_class", "closing_credit") == ("Försäljning", 3, 100_000)
    assert closing(pair, "5010") == 60_000
    assert "1910" not in rows
    # No closing entry in these books: both variants are the same.
    assert pair.pre_closing is pair.full

  def test_keeps_what_the_import_added_to_an_unbalanced_files_ingaende_balans_where_it_was_booked(self) -> None:
    pair = read(UNBALANCED, UNBALANCED_BOOKS, "2099")
    assert closing(pair, "2099") == -60_000
    totals = map_trial_balances_to_k2(CURRENT, pair).totals
    assert (totals.tillgangar.previous, totals.eget_kapital_skulder.previous) == (185_000, 185_000)

  @pytest.mark.parametrize(
    ("content", "words"),
    [
      (file(IB, UB, RES, ['#VER A 1 20240115 "Hyra"', "{", "#TRANS 5010 {} 1000.00", "#TRANS 1910 {} -1000.00", "}"]), "verifikationer"),
      (file(IB, RES), "#UB"),
      (file(IB, UB), "jämnt"),
      (file(IB, UB, RES).replace("#RAR 0 20240101 20241231", "#RAR 0 20240101 20240630"), "2024-06-30"),
      (file(IB, UB, RES, ["#RES 0 6110 1000.00", "#UB 0 1910 184000.00"]), "konto 6110"),
      (file(IB, UB, RES, ["#IB 0 1510 500.00", "#UB 0 1510 500.00", "#IB 0 2890 -500.00", "#UB 0 2890 -500.00"]), "konto 1510"),
      (file(IB, UB, ["#RES 0 3010 -90000.00", "#RES 0 5010 60000.00"]), "jämnt"),
    ],
    ids=[
      "a file with verifikat",
      "a file without #UB",
      "a file without #RES whose balances moved",
      "a file of another year",
      "a file that moves an account the import did not map",
      "a file that holds unchanged balances on accounts the import did not map",
      "a file whose close does not balance against its opening",
    ],
  )
  def test_refuses_saying_why(self, content: str, words: str) -> None:
    assert words in refusal(content)

  def test_refuses_a_year_whose_books_open_on_other_balances_than_the_file(self) -> None:
    # Continued from the books (the file's #IB never booked), with another opening.
    carried = [ib_row("1930", "Bank", 80_000, 0), ib_row("2081", "Aktiekapital", 0, 25_000), ib_row("2091", "Balanserad vinst", 0, 55_000)]
    assert "konto 1930" in refusal(file(IB, UB, RES), carried)
    # The import's own difference is allowed only on the account it booked it on.
    assert "konto 2099" in refusal(file(IB, UB, RES), [*BOOKS, ib_row("2099", "Årets resultat", 0, 1)])

  def test_reads_a_dormant_year_without_res_and_a_close_within_the_ore(self) -> None:
    assert closing(read(file(IB, ["#UB 0 1910 85000.00", "#UB 0 2081 -25000.00", "#UB 0 2091 -60000.00"])), "1930") == 85_000
    assert read(file(IB, ["#UB 0 1910 185000.01", *UB[1:]], RES)).full

  def test_refuses_a_year_whose_books_never_got_the_ingaende_balans_and_reads_one_that_opens_at_zero(self) -> None:
    assert "ingående" in refusal(file(IB, UB, RES), [])
    # A first year: nothing to open on, the file starts from zero too.
    assert closing(read(file(["#UB 0 1910 100000.00", "#UB 0 2081 -25000.00", "#UB 0 2440 -35000.00"], RES), []), "1930") == 100_000

  @pytest.mark.parametrize(
    ("ub_2099", "res_8999"),
    [([], []), (["#UB 0 2099 -40000.00"], ["#RES 0 8999 40000.00"])],
    ids=["left open in the source system", "closed in the source system (8999 against 2099)"],
  )
  def test_gives_the_k2_mapping_a_balanced_comparison_year(self, ub_2099: list[str], res_8999: list[str]) -> None:
    mapping = map_trial_balances_to_k2(CURRENT, read(file(IB, UB, ub_2099, RES, res_8999)))
    assert mapping.totals.arets_resultat.previous == 40_000
    assert mapping.rr["Nettoomsattning"].previous == 100_000
    assert mapping.totals.tillgangar.previous == 185_000
    assert mapping.totals.eget_kapital_skulder.previous == 185_000
    assert mapping.br["AretsResultatEgetKapital"].previous == 40_000
    assert mapping.br["BalanseratResultat"].previous == 60_000


class Archive:
  """A company's imports of 2024 and the archived files behind them; read_sie_job_source refuses a missing or changed file."""

  def __init__(self, session: AsyncSession, seeded: Seeded, year: UUID) -> None:
    self.session, self.seeded, self.year, self.files, self.downloads = session, seeded, year, dict[str, str](), list[str]()

  async def add(
    self,
    content: str = file(IB, UB, RES),
    *,
    edit: Callable[[dict[str, Any]], None] | None = None,
    seeded: Seeded | None = None,
    year: UUID | None = None,
    **fields: Any,
  ) -> str:
    owner = seeded or self.seeded
    file_hash = hashlib.sha256(content.encode()).hexdigest()
    path = f"{owner.company_id}/sie-jobs/{file_hash}.se"
    self.files[path] = content
    mappings = [
      {
        "sourceAccount": source,
        "sourceName": source,
        "targetAccount": target,
        "targetName": target,
        "confidence": 1,
        "matchType": "exact",
        "isOverride": False,
      }
      for source, target in ACCOUNT_MAP.items()
    ]
    manifest: dict[str, Any] = {"input": {"sourceHash": file_hash, "mappings": mappings}}
    if edit:
      edit(manifest)
    values: dict[str, Any] = {
      "company_id": owner.company_id,
      "user_id": owner.user_id,
      "fiscal_period_id": year or self.year,
      "filename": "saldo-2024.se",
      "sie_type": 4,
      "fiscal_year_start": date(2024, 1, 1),
      "fiscal_year_end": date(2024, 12, 31),
      "status": "completed",
      "job_state": "completed",
      "job_phase": "finalize",
      "job_kind": "import",
      # Counts the import's own ingående balans verifikat.
      "transactions_count": 1,
      "file_storage_path": path,
      "file_hash": file_hash,
      "manifest": manifest,
    }
    self.session.add(SieImport(**values | fields))
    await self.session.flush()
    return path

  async def source(self, _session: Any, job: SieImport) -> str:
    path = str(job.file_storage_path)
    self.downloads.append(path)
    if hashlib.sha256(self.files.get(path, "").encode()).hexdigest() != job.file_hash:
      raise RuntimeError("Importens arkivfil kunde inte läsas.")
    return self.files[path]

  async def read(self, books: list[dict[str, Any]] = BOOKS, **year: Any) -> BalanceFileYearReading | None:
    asked = replace(BooksYear(str(self.year), START, END, books), **year)
    return (await load_balance_file_years(self.session, self.seeded.company_id, [asked])).get(str(self.year))


async def _year_2024(session: AsyncSession, seeded: Seeded) -> UUID:
  return await insert_fiscal_period(session, seeded.user_id, seeded.company_id, name="2024", period_start=date(2024, 1, 1), period_end=date(2024, 12, 31))


@pytest_asyncio.fixture
async def archive(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Archive:
  seeded = await seed_company(session)
  archive = Archive(session, seeded, await _year_2024(session, seeded))
  monkeypatch.setattr("api.sie.service.read_sie_job_source", archive.source)
  return archive


@pytest.mark.asyncio
class TestLoadBalanceFileYears:
  async def test_reads_the_years_archived_file(self, archive: Archive) -> None:
    path = await archive.add()
    reading = await archive.read()
    assert isinstance(reading, BalanceFileYearRead)
    assert (reading.filename, closing(reading.pair, "1930"), archive.downloads) == ("saldo-2024.se", 185_000, [path])

  async def test_reads_imports_in_place_in_the_company_only(self, archive: Archive) -> None:
    other = await seed_company(archive.session)
    await archive.add(seeded=other, year=await _year_2024(archive.session, other))
    await archive.add(seeded=other)
    await archive.add(status="failed", job_state="failed")
    assert (await archive.read(), archive.downloads) == (None, [])

  async def test_leaves_out_a_year_without_an_import_in_place(self, archive: Archive) -> None:
    assert await archive.read() is None

  async def test_reads_nothing_when_two_imports_are_in_place_for_the_year(self, archive: Archive) -> None:
    await archive.add()
    await archive.add(file(IB, UB, RES, [""]))
    reading = await archive.read()
    assert isinstance(reading, BalanceFileYearNotUsed)
    assert "flera" in reading.reason
    assert archive.downloads == []

  @pytest.mark.parametrize("case", ["the import is from before archived files", "the manifest is for another file"])
  async def test_says_why_it_reads_nothing(self, archive: Archive, case: str) -> None:
    if case == "the manifest is for another file":
      await archive.add(edit=lambda manifest: manifest["input"].update(sourceHash="x"))
    else:
      await archive.add(job_state=None, job_phase=None, job_kind=None, file_storage_path=None)
    reading = await archive.read()
    assert isinstance(reading, BalanceFileYearNotUsed)
    assert "sparad" in reading.reason
    assert archive.downloads == []

  async def test_passes_on_the_files_own_refusal(self, archive: Archive) -> None:
    await archive.add()
    reading = await archive.read(period_end="2025-03-31")
    assert isinstance(reading, BalanceFileYearNotUsed)
    assert reading.filename == "saldo-2024.se"
    assert "är ett annat än årets" in reading.reason

  async def test_gives_a_file_without_rar_the_year_the_import_gave_it(self, archive: Archive) -> None:
    await archive.add(file(IB, UB, RES).replace("#RAR 0 20240101 20241231\n", ""), edit=lambda m: m["input"].update(fiscalYear={"start": START, "end": END}))
    assert isinstance(await archive.read(), BalanceFileYearRead)

  @pytest.mark.parametrize("named", [True, False])
  async def test_allows_the_imports_own_difference_on_the_account_the_manifest_names(self, archive: Archive, named: bool) -> None:
    await archive.add(UNBALANCED, edit=(lambda manifest: manifest.update(openingBalanceDifferenceAccount="2099")) if named else None)
    reading = await archive.read(UNBALANCED_BOOKS)
    assert isinstance(reading, BalanceFileYearRead if named else BalanceFileYearNotUsed)

  async def test_is_a_failed_read_when_the_archived_file_has_changed_or_is_gone(self, archive: Archive) -> None:
    path = await archive.add()
    archive.files[path] += "\n#UB 0 1910 1.00"
    assert await archive.read() == BalanceFileYearFailed("saldo-2024.se")
    del archive.files[path]
    assert await archive.read() == BalanceFileYearFailed("saldo-2024.se")

  async def test_asks_for_nothing_without_a_year_to_read(self) -> None:
    unused: Any = None
    assert await load_balance_file_years(unused, uuid4(), []) == {}
