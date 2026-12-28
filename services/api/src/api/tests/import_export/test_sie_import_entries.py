"""The opening balance and migration adjustment verifikat of an SIE import (the validateIBBalance and
buildSIEOpeningBalanceEntry cases of src/lib/import/__tests__/sie-import.test.ts, and all of
sie-import-legal-form-difference-account.test.ts), with the branches of the split, the resultatavslut and the adjustment
that their own suites (import_export.api.11 and .20) reach through the job.

The amounts of a difference are checked per form because an enskild firma closes its result to 2010 and a förening to 2069:
an imbalance on 2099 landed where their year-end never looks."""

import hashlib
from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.companies.entity_type import result_closing_accounts
from api.sie import service
from api.sie.import_entries import (
  build_sie_migration_adjustment_entry,
  build_sie_opening_balance_entry,
  movements_before_result_closing,
  resolve_accumulating_dimensions,
  result_closing_movements_of,
  validate_ib_balance,
)
from api.sie.object_balances import plan_object_balances
from api.tests.import_export.sie_files import balances, identity, mapping, parsed_file, sek, voucher
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def opening(*rows: tuple[str, float]) -> dict[str, Any]:
  return parsed_file(openingBalances=balances(*rows))


class TestValidateIbBalance:
  def test_a_balanced_opening_balance_needs_no_adjustment(self) -> None:
    result = validate_ib_balance(opening(("1510", 50000), ("2440", -50000)), identity("1510", "2440"))
    assert (result.rounding_adjustment, result.file_imbalance, result.excluded_accounts_total, len(result.lines)) == (0, 0, 0, 2)

  def test_half_a_krona_is_adjusted(self) -> None:
    result = validate_ib_balance(opening(("1510", 50000.5), ("2440", -50000)), identity("1510", "2440"))
    assert (result.rounding_adjustment, result.file_imbalance) == (sek("0.5"), sek("0.5"))

  def test_one_ore_is_booked_and_not_dropped(self) -> None:
    # In production this passed the preparation without a balancing line, and the import refused the verifikat.
    result = validate_ib_balance(opening(("1930", 1092065.44), ("2081", -1092065.43)), identity("1930", "2081"))
    assert (result.rounding_adjustment, result.file_imbalance) == (sek("0.01"), sek("0.01"))

  def test_one_ore_on_the_credit_side_too(self) -> None:
    result = validate_ib_balance(opening(("1930", 2318713.0), ("2081", -2318713.01)), identity("1930", "2081"))
    assert result.rounding_adjustment == sek("-0.01")

  def test_a_result_never_moved_to_equity_is_the_files_own_imbalance(self) -> None:
    result = validate_ib_balance(opening(("1510", 50100), ("2440", -50000)), identity("1510", "2440"))
    assert (result.rounding_adjustment, result.file_imbalance, result.excluded_accounts_total) == (100, 100, 0)

  def test_an_account_left_out_of_the_mapping_is_told_apart(self) -> None:
    # Fortnox's 0099 carries a balance: the file balances, the mapped accounts do not.
    result = validate_ib_balance(opening(("1510", 50000), ("2440", -150000), ("0099", 100000)), identity("1510", "2440"))
    assert (result.file_imbalance, result.rounding_adjustment, result.excluded_accounts_total, len(result.lines)) == (0, -100000, 100000, 2)

  def test_another_years_balances_are_ignored(self) -> None:
    rows = [*balances(("1510", 50000), ("2440", -50000)), *balances(("1510", 99999), year=-1)]
    result = validate_ib_balance(parsed_file(openingBalances=rows), identity("1510", "2440"))
    assert (result.rounding_adjustment, len(result.lines)) == (0, 2)

  def test_lines_of_a_balance_derived_from_last_years_ub(self) -> None:
    closing = [*balances(("1930", 37400.78), ("2440", -37400.78), year=-1), *balances(("1930", 160406), ("2440", -160406))]
    result = validate_ib_balance(parsed_file(openingBalances=[], closingBalances=closing), identity("1930", "2440"))
    assert result.lines == [
      {"account_number": "1930", "debit_amount": sek("37400.78"), "credit_amount": 0, "line_description": "IB 1930"},
      {"account_number": "2440", "debit_amount": 0, "credit_amount": sek("37400.78"), "line_description": "IB 2440"},
    ]
    assert (result.rounding_adjustment, result.file_imbalance) == (0, 0)

  def test_the_imbalance_of_a_derived_balance_that_lacks_last_years_result(self) -> None:
    closing = balances(("1930", 37400.78), ("2440", -30000), year=-1)
    result = validate_ib_balance(parsed_file(openingBalances=[], closingBalances=closing), identity("1930", "2440"))
    assert (result.rounding_adjustment, result.file_imbalance) == (sek("7400.78"), sek("7400.78"))


FORMS = pytest.mark.parametrize(("form", "closing"), [("ideell_forening", "2069"), ("enskild_firma", "2010"), ("aktiebolag", "2099")])


class TestOpeningBalanceEntry:
  def test_a_one_ore_difference_gets_a_balancing_line(self) -> None:
    parsed, accounts = opening(("1930", 1092065.44), ("2081", -1092065.43)), identity("1930", "2081")
    entry = build_sie_opening_balance_entry("fp-1", parsed, accounts, validate_ib_balance(parsed, accounts).rounding_adjustment, "IB", "2099")
    assert entry is not None
    assert len(entry["lines"]) == 3
    assert entry["lines"][2] == {
      "account_number": "2099",
      "debit_amount": 0,
      "credit_amount": sek("0.01"),
      "line_description": "Avrundningsdifferens vid SIE-import, 0.01 SEK",
    }
    assert sum(line["debit_amount"] for line in entry["lines"]) == sum(line["credit_amount"] for line in entry["lines"])

  @FORMS
  def test_the_difference_goes_to_the_legal_forms_own_account(self, form: Any, closing: str) -> None:
    assert result_closing_accounts(form)["closing"] == closing
    entry = build_sie_opening_balance_entry("fp-1", opening(("1930", 5000), ("2010", -4000)), identity("1930", "2010"), 1000, "M", closing)
    assert entry is not None
    booked = [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in entry["lines"]]
    assert (closing, 0, 1000) in booked
    assert closing == "2099" or "2099" not in {account for account, *_ in booked}

  def test_heads_the_verifikat_and_says_when_it_was_derived(self) -> None:
    entry = build_sie_opening_balance_entry("fp-1", opening(("1930", 1), ("2081", -1)), identity("1930", "2081"), 0, "IB", "2099")
    assert entry is not None
    assert {key: entry[key] for key in entry if key != "lines"} == {
      "fiscal_period_id": "fp-1",
      "entry_date": "2024-01-01",
      "description": "Ingående balanser från SIE-import",
      "source_type": "opening_balance",
      "voucher_series": "IB",
    }
    derived = parsed_file(openingBalances=[], closingBalances=balances(("1930", 1), ("2081", -1), ("3001", 9), year=-1))
    entry = build_sie_opening_balance_entry("fp-1", derived, identity("1930", "2081", "3001"), 0, "IB", "2099")
    assert entry is not None
    assert entry["description"] == "Ingående balanser från SIE-import (härledda från föregående års utgående balans)"
    # A result account opens at zero.
    assert [line["account_number"] for line in entry["lines"]] == ["1930", "2081"]

  def test_there_is_none_without_balances_or_mapped_accounts(self) -> None:
    assert build_sie_opening_balance_entry("fp-1", opening(), identity("1930"), 0, "IB", "2099") is None
    assert build_sie_opening_balance_entry("fp-1", opening(("1930", 1)), {}, 0, "IB", "2099") is None

  def test_splits_an_account_per_project_and_leaves_the_rest_untagged(self) -> None:
    objects = [
      {"yearIndex": 0, "account": account, "dimNo": "6", "code": code, "amount": amount}
      for account, code, amount in (("1510", "P1", 300), ("1510", "P2", 200), ("1470", "P1", 50), ("2650", "P1", -40), ("9999", "P1", 1))
    ]
    parsed = {**opening(("1510", 1000), ("2650", -1000)), "objectOpeningBalances": objects}
    entry = build_sie_opening_balance_entry("fp-1", parsed, identity("1510", "1470", "2650"), 0, "IB", "2099")
    assert entry is not None
    assert [(line["account_number"], line["debit_amount"] - line["credit_amount"], line.get("dimensions")) for line in entry["lines"]] == [
      ("1510", 300, {"6": "P1"}),
      ("1510", 200, {"6": "P2"}),
      ("1510", 500, None),
      # A VAT account is one untagged line.
      ("2650", -1000, None),
      # Objects on an account whose own balance is zero net to it.
      ("1470", 50, {"6": "P1"}),
      ("1470", -50, None),
    ]

  @pytest.mark.asyncio
  async def test_reads_the_accumulating_dimensions_or_falls_back_to_projekt(self, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("DELETE FROM dimensions WHERE company_id = :c"), {"c": company})
    await session.execute(
      text("INSERT INTO dimensions (company_id, sie_dim_no, name, resets_annually) VALUES (:c, 7, 'Uppdrag', false), (:c, 8, 'Region', true)"),
      {"c": company},
    )
    assert await resolve_accumulating_dimensions(session, company) == {"7"}
    await session.execute(text("ALTER TABLE dimensions RENAME TO dimensions_hidden"))
    assert await resolve_accumulating_dimensions(session, company) == {"6"}


class TestPlanObjectBalances:
  @staticmethod
  def row(account: str, dim: str, code: str, amount: float) -> dict[str, Any]:
    return {"yearIndex": 0, "account": account, "dimNo": dim, "code": code, "amount": amount}

  def test_says_why_a_row_splits_nothing(self) -> None:
    rows = [self.row("3001", "6", "P1", 1), self.row("2611", "6", "P1", 1), self.row("1510", "1", "KS", 1), self.row("1510", "6", 'P"', 1)]
    plan = plan_object_balances(rows, {"6"})
    assert (plan.by_account, plan.applied) == ({}, 0)
    assert plan.skipped == {"result_account": 1, "vat_account": 1, "resetting_dimension": 1, "invalid_code": 1, "second_dimension": 0}

  def test_sums_repeated_rows_and_splits_on_projekt_when_there_are_two_dimensions(self) -> None:
    rows = [self.row("1510", "20", "X", 5), self.row("1510", "7", "U", 5), self.row("1510", "6", "P1", 0.1), self.row("1510", "6", "P1", 0.2)]
    plan = plan_object_balances(rows, {"6", "7", "20"})
    assert plan.by_account == {"1510": [{"dimensions": {"6": "P1"}, "amount": sek("0.3")}]}
    assert (plan.applied, plan.skipped["second_dimension"]) == (2, 2)
    (several,) = plan.multi_dimension_accounts
    assert (several.account, several.used_dim_no, several.ignored_dim_nos) == ("1510", "6", ["7", "20"])


class TestResultClosing:
  @staticmethod
  def entry(day: str, *lines: tuple[str, int]) -> dict[str, Any]:
    return {"date": day, "lines": [{"account_number": a, "debit_amount": max(n, 0), "credit_amount": max(-n, 0)} for a, n in lines]}

  def test_reads_the_resultatavslut_of_the_years_last_day(self) -> None:
    entries = [
      self.entry("2024-12-31", ("3001", 1000), ("5010", -400), ("2099", -600)),
      self.entry("2024-12-30", ("3001", 7), ("2099", -7)),
      self.entry("2024-12-31", ("3001", 5), ("1930", -5)),
      self.entry("2024-12-31", ("3001", 5), ("5010", -5)),
    ]
    assert result_closing_movements_of(entries, "2024-12-31", "2099") == {"3001": 1000, "5010": -400, "2099": -600}
    assert result_closing_movements_of(entries, None, "2099") == {}

  def test_takes_the_closing_off_only_when_res_is_the_result_before_it(self) -> None:
    imported = {"3001": sek("0"), "5010": sek("0"), "1930": sek("600"), "2099": sek("-600")}
    closing = {"3001": sek("1000"), "5010": sek("-400"), "2099": sek("-600")}
    assert movements_before_result_closing({"3001": -1000.0, "5010": 400.0}, imported, closing) == {**imported, "3001": -1000, "5010": 400}
    # #RES written after the closing.
    assert movements_before_result_closing({"3001": 0.0, "5010": 0.0}, imported, closing) == imported


class TestMigrationAdjustment:
  SKIPPED = ({"voucherId": "A2", "date": "2024-03-01", "reason": "unbalanced"}, {"voucherId": "A7", "date": "2024-02-01", "reason": "unmapped"})

  @staticmethod
  def file(*, res: float = -800) -> dict[str, Any]:
    return parsed_file(
      openingBalances=balances(("1930", 100), ("2081", -100)),
      closingBalances=balances(("1930", 900), ("2081", -100)),
      resultBalances=balances(("3001", res)),
    )

  def test_books_what_the_skipped_verifikat_moved(self) -> None:
    result = build_sie_migration_adjustment_entry(
      "fp-1", self.file(), identity("1930", "2081", "3001"), {"1930": sek("500"), "3001": sek("-500")}, self.SKIPPED
    )
    assert (result.delta_accounts, result.warnings) == (2, [])
    assert result.input == {
      "fiscal_period_id": "fp-1",
      "entry_date": "2024-12-31",
      "description": "Omföringsverifikation: justering för 2 exkluderade verifikationer (A2-A7, 2024-02-01-2024-03-01) vid SIE-import",
      "source_type": "import",
      "voucher_series": "M",
      "lines": [
        {
          "account_number": "1930",
          "debit_amount": 300,
          "credit_amount": 0,
          "line_description": "Justering konto 1930: delta 300 SEK från 2 exkl. verifikationer",
        },
        {
          "account_number": "3001",
          "debit_amount": 0,
          "credit_amount": 300,
          "line_description": "Justering konto 3001: delta -300 SEK från 2 exkl. verifikationer",
        },
      ],
    }

  def test_closes_what_the_lines_are_off_by_on_3740(self) -> None:
    result = build_sie_migration_adjustment_entry(
      "fp-1", self.file(res=-800.4), identity("1930", "2081", "3001"), {"1930": sek("500"), "3001": sek("-500")}, [], 3
    )
    assert result.input is not None
    assert result.input["lines"][2] == {
      "account_number": "3740",
      "debit_amount": sek("0.4"),
      "credit_amount": 0,
      "line_description": "Öresutjämning omföringsverifikation",
    }
    assert result.input["description"] == "Omföringsverifikation: justering för 3 exkluderade verifikationer (?-?, ?-?) vid SIE-import"

  def test_books_nothing_when_the_movements_agree_or_the_file_has_no_closing_balances(self) -> None:
    accounts = identity("1930", "2081", "3001")
    agreed = build_sie_migration_adjustment_entry("fp-1", self.file(), accounts, {"1930": sek("800"), "3001": sek("-800")}, self.SKIPPED)
    assert (agreed.input, agreed.delta_accounts, agreed.warnings) == (None, 0, [])
    assert build_sie_migration_adjustment_entry("fp-1", parsed_file(), accounts, {"1930": sek("5")}, self.SKIPPED).input is None

  def test_does_not_book_the_years_result_a_second_time_after_a_resultatavslut(self) -> None:
    imported = {"1930": sek("800"), "3001": sek("0"), "2099": sek("0")}
    arguments = ("fp-1", self.file(), identity("1930", "2081", "3001"), imported, [])
    assert build_sie_migration_adjustment_entry(*arguments, result_closing={"3001": sek("800"), "2099": sek("-800")}).input is None
    assert build_sie_migration_adjustment_entry(*arguments).input is not None

  def test_warns_of_a_balance_in_the_wrong_record(self) -> None:
    parsed = parsed_file(openingBalances=balances(("3001", 1)), closingBalances=balances(("3001", 1)), resultBalances=balances(("1930", 1)))
    result = build_sie_migration_adjustment_entry("fp-1", parsed, {"3001": "3041", "1930": "1930"}, {}, [])
    assert result.input is None
    assert result.warnings == [
      "P&L-konto 3001 (→3041) förekommer i #IB: ignoreras för resultaträkning",
      "P&L-konto 3001 (→3041) förekommer i #UB: ignoreras för resultaträkning",
      "Balanskonto 1930 (→1930) förekommer i #RES: ignoreras för balansräkning",
    ]


def test_a_verifikat_that_is_the_opening_balance_leaves_nothing_to_derive() -> None:
  closing = balances(("1930", 10), ("2010", -10), year=-1)
  standing_in = voucher("A", 1, ("1930", 10), ("2010", -10), day=date(2024, 1, 1), description="Ingående saldo")
  parsed = parsed_file(openingBalances=[], closingBalances=closing, vouchers=[standing_in])
  assert service.get_effective_opening_balances(parsed) == {"balances": [], "derivedFromPriorYearUB": False}
  deposit = {**standing_in, "description": "Ingående balans aktiekapital"}
  assert service.get_effective_opening_balances({**parsed, "vouchers": [deposit]})["derivedFromPriorYearUB"] is True


@pytest.mark.asyncio
@pytest.mark.needs_stub("api.sie.service: start_sie_import_job, parse_sie_file, validate_sie_job_input")
async def test_the_job_seals_the_forenings_account_and_books_the_difference_on_it(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  from api.tests.bookkeeping.sie_jobs import job_manifest, seed_sie_job

  job = await seed_sie_job(session)
  await session.execute(text("UPDATE companies SET entity_type = 'ideell_forening' WHERE id = :c"), {"c": job.s.company_id})
  source = "#RAR 0 20260101 20261231\n#IB 0 1930 5000\n#IB 0 2010 -4000"
  file_hash = hashlib.sha256(source.encode()).hexdigest()
  options = {"filename": "formen.si", "createFiscalPeriod": False, "importOpeningBalances": True, "importTransactions": False}
  given = {"version": 1, "sourceHash": file_hash, "mappings": [mapping("1930", "1930"), mapping("2010", "2010")], "options": options}
  await job.start(file_hash, job_manifest(input=given))
  row = await job.claim()
  assert row is not None

  async def read_source(*_args: Any) -> str:
    return source

  monkeypatch.setattr(service, "read_sie_job_source", read_source)
  assert await service.prepare_sie_job(session, row, float("inf")) is True

  payload = (await session.execute(text("SELECT payload FROM sie_import_chunks WHERE import_id = :i AND phase = 'finalize'"), {"i": job.id})).scalar_one()
  booked = {line["account_number"]: line["credit_amount"] for line in payload[0]["lines"]}
  assert booked["2069"] == 1000
  assert "2099" not in booked
  manifest = (await session.execute(text("SELECT manifest FROM sie_imports WHERE id = :i"), {"i": job.id})).scalar_one()
  assert (manifest["openingBalanceRounding"], manifest["openingBalanceDifferenceAccount"]) == (1000, "2069")
