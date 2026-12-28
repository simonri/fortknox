"""Port of src/lib/import/__tests__/account-sync.test.ts: the chart sync on a real chart_of_accounts. What the TS mocked as
a refused statement is a trigger that raises."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.accounts.bas_reference import get_bas_reference
from api.models.user import User
from api.sie import account_sync
from api.sie.account_sync import INSERT_CHUNK_SIZE, build_sie_account_rows, build_sie_vat_defaults, sync_mapped_accounts
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

NOTHING = {"created": 0, "renamed": 0, "renamedAccounts": [], "renameFailed": 0, "error": None}


def mapping(source: str, target: str, name: str = "", **over: Any) -> dict[str, Any]:
  base = {"sourceAccount": source, "targetAccount": target, "sourceName": name, "targetName": "", "confidence": 1, "matchType": "exact", "isOverride": False}
  return {**base, **over}


def bas_name(number: str) -> str:
  reference = get_bas_reference(number)
  assert reference is not None
  return reference["account_name"]


def full_chart(count: int) -> list[dict[str, Any]]:
  return [mapping(str(number), str(number), f"Konto {number}") for number in range(1000, 1000 + count)]


class Chart:
  def __init__(self, session: AsyncSession, company: UUID, user_id: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user_id, self._monkeypatch = session, company, user_id, monkeypatch
    # Rows per INSERT.
    self.statements: list[int] = []
    insert = account_sync._insert_accounts

    async def counted(session: AsyncSession, rows: Sequence[Any]) -> int:
      self.statements.append(len(rows))
      return await insert(session, rows)

    monkeypatch.setattr(account_sync, "_insert_accounts", counted)

  async def sync(self, *mappings: dict[str, Any], names: bool = True) -> dict[str, Any]:
    return await sync_mapped_accounts(self.session, self.company, self.user_id, mappings, names)

  async def has(self, **accounts: str) -> None:
    """Accounts there already, `a1930="Företagskonto"`."""
    rows = [
      account_sync._insert_row(number.removeprefix("a"), name, self.company, self.user_id, None) | {"is_system_account": True}
      for number, name in accounts.items()
    ]
    await account_sync._insert_accounts(self.session, rows)
    self.statements.clear()

  async def rows(self) -> dict[str, dict[str, Any]]:
    found = await self.session.execute(text("SELECT * FROM chart_of_accounts WHERE company_id = :c ORDER BY account_number"), {"c": self.company})
    return {row["account_number"]: dict(row) for row in found.mappings()}

  async def refuse(self, operation: str, message: str, number: str | None = None) -> None:
    """The database refuses the operation (on one account)."""
    condition = f"WHEN (NEW.account_number = '{number}')" if number else ""
    await self.session.execute(text(f"CREATE FUNCTION pg_temp.refuse() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION '{message}'; END $$"))
    await self.session.execute(
      text(f"CREATE TRIGGER aa_refuse BEFORE {operation} ON chart_of_accounts FOR EACH ROW {condition} EXECUTE FUNCTION pg_temp.refuse()")
    )

  def unseen(self, number: str) -> None:
    """A concurrent import creates the account right after the chart is read."""
    read = account_sync._account_names

    async def names(session: AsyncSession, company_id: Any, numbers: Sequence[str]) -> dict[str, str]:
      return {at: name for at, name in (await read(session, company_id, numbers)).items() if at != number}

    self._monkeypatch.setattr(account_sync, "_account_names", names)


@pytest_asyncio.fixture
async def chart(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Chart:
  await session.execute(text("DELETE FROM chart_of_accounts WHERE company_id = :c"), {"c": company})
  return Chart(session, company, user.id, monkeypatch)


@pytest.mark.asyncio
class TestCreate:
  @pytest.mark.parametrize("rate", [0.25, None])
  async def test_keeps_a_reviewed_vat_treatment_with_its_own_rate_when_none_is_set(self, chart: Chart, rate: float | None) -> None:
    reviewed = mapping("4056", "4056", "Inköp varor 25% EU", defaultVatTreatment="reverse_charge_eu_goods", defaultVatRate=rate, vatTreatmentReviewed=True)
    assert (await chart.sync(reviewed))["error"] is None
    row = (await chart.rows())["4056"]
    assert (row["default_vat_treatment"], row["default_vat_rate"]) == ("reverse_charge_eu_goods", Decimal("0.25"))

  async def test_names_a_missing_account_by_bas_when_the_file_has_no_name(self, chart: Chart) -> None:
    result = await chart.sync(mapping("1930", "1930"))
    assert result == {**NOTHING, "created": 1}
    assert {number: row["account_name"] for number, row in (await chart.rows()).items()} == {"1930": bas_name("1930")}

  async def test_names_it_as_the_file_does_with_the_rest_from_bas(self, chart: Chart) -> None:
    assert (await chart.sync(mapping("1930", "1930", "Företagskonto Swedbank", targetName=bas_name("1930"))))["error"] is None
    reference = get_bas_reference("1930")
    assert reference is not None
    row = (await chart.rows())["1930"]
    assert (row["account_name"], row["sort_order"], row["is_system_account"], row["company_id"]) == ("Företagskonto Swedbank", 1930, False, chart.company)
    taken = ("account_class", "account_group", "account_type", "normal_balance", "k2_excluded", "description")
    assert {key: row[key] for key in taken} == {key: reference[key] for key in taken}

  async def test_a_remapped_target_keeps_its_bas_name(self, chart: Chart) -> None:
    """The file's name describes 1910, not 1930."""
    await chart.sync(mapping("1910", "1930", "Kassa special"))
    assert (await chart.rows())["1930"]["account_name"] == bas_name("1930")

  async def test_creates_a_sub_account_outside_bas_from_its_number(self, chart: Chart) -> None:
    assert get_bas_reference("1932") is None
    await chart.sync(mapping("1932", "1932", "Sparkonto SBAB", targetName="Sparkonto SBAB", matchType="bas_range"))
    row = (await chart.rows())["1932"]
    assert (row["account_name"], row["account_class"], row["account_group"]) == ("Sparkonto SBAB", 1, "19")
    assert (row["account_type"], row["normal_balance"]) == ("asset", "debit")

  async def test_without_the_files_names_a_sub_account_takes_the_targets_first(self, chart: Chart) -> None:
    await chart.sync(mapping("1932", "1932", "Sparkonto (källa)", targetName="Sparkonto (mål)"), names=False)
    assert (await chart.rows())["1932"]["account_name"] == "Sparkonto (mål)"

  async def test_without_the_files_names_a_bas_account_takes_bas(self, chart: Chart) -> None:
    result = await chart.sync(mapping("1930", "1930", "Företagskonto Swedbank"), names=False)
    assert (await chart.rows())["1930"]["account_name"] == bas_name("1930")
    assert result["renamed"] == 0

  async def test_a_blank_name_is_none(self, chart: Chart) -> None:
    await chart.has(a1510="Kundfordringar")
    result = await chart.sync(mapping("1510", "1510", "   "), mapping("1930", "1930", "  "))
    rows = await chart.rows()
    assert (rows["1510"]["account_name"], rows["1930"]["account_name"]) == ("Kundfordringar", bas_name("1930"))
    assert (result["created"], result["renamed"]) == (1, 0)

  async def test_an_account_nothing_names_is_called_by_its_number(self, chart: Chart) -> None:
    await chart.sync(mapping("1932", "1932"))
    assert (await chart.rows())["1932"]["account_name"] == "Konto 1932"

  async def test_an_account_another_import_made_meanwhile_is_left_and_not_counted(self, chart: Chart) -> None:
    await chart.has(a1930="Den andra importens")
    chart.unseen("1930")
    assert await chart.sync(mapping("1930", "1930")) == NOTHING
    assert chart.statements == [1]
    assert (await chart.rows())["1930"]["account_name"] == "Den andra importens"

  async def test_a_refused_insert_is_the_error_and_nothing_is_renamed(self, chart: Chart) -> None:
    await chart.has(a1510="Gammalt namn")
    await chart.refuse("INSERT", "permission denied")
    result = await chart.sync(mapping("1930", "1930", "Eget namn"), mapping("1510", "1510", "Nytt namn"))
    assert result == {**NOTHING, "error": "permission denied"}
    assert (await chart.rows())["1510"]["account_name"] == "Gammalt namn"

  async def test_a_chart_that_cannot_be_read_is_the_error(self, chart: Chart) -> None:
    await chart.session.execute(text("ALTER TABLE chart_of_accounts RENAME TO chart_elsewhere"))
    result = await chart.sync(mapping("1930", "1930"))
    assert result["error"] == 'relation "chart_of_accounts" does not exist'
    assert chart.statements == []

  async def test_mappings_without_a_target_do_nothing(self, chart: Chart) -> None:
    await chart.session.execute(text("ALTER TABLE chart_of_accounts RENAME TO chart_elsewhere"))
    assert await chart.sync(mapping("1930", "")) == NOTHING


@pytest.mark.asyncio
class TestRename:
  async def test_renames_an_account_the_file_calls_something_else(self, chart: Chart) -> None:
    await chart.has(a1930=bas_name("1930"))
    before = (await chart.rows())["1930"]
    result = await chart.sync(mapping("1930", "1930", "Företagskonto Swedbank", targetName=bas_name("1930")))
    # The name alone: a seeded account stays one.
    assert (await chart.rows())["1930"] == {**before, "account_name": "Företagskonto Swedbank"}
    assert result == {**NOTHING, "renamed": 1, "renamedAccounts": [{"accountNumber": "1930", "from": bas_name("1930"), "to": "Företagskonto Swedbank"}]}

  async def test_an_equal_name_is_not_written(self, chart: Chart) -> None:
    await chart.has(a1930="Företagskonto Swedbank")
    await chart.refuse("UPDATE", "written")
    assert await chart.sync(mapping("1930", "1930", "Företagskonto Swedbank")) == NOTHING

  async def test_never_renames_without_the_files_names(self, chart: Chart) -> None:
    await chart.has(a1930="Gammalt namn")
    assert await chart.sync(mapping("1930", "1930", "Företagskonto Swedbank"), names=False) == NOTHING
    assert (await chart.rows())["1930"]["account_name"] == "Gammalt namn"

  async def test_never_renames_a_target_after_another_source(self, chart: Chart) -> None:
    await chart.has(a1930="Företagskonto")
    assert await chart.sync(mapping("1910", "1930", "Kassa special")) == NOTHING
    assert (await chart.rows())["1930"]["account_name"] == "Företagskonto"

  async def test_the_last_of_two_names_wins(self, chart: Chart) -> None:
    await chart.has(a1930="Gammalt namn")
    result = await chart.sync(mapping("1930", "1930", "Första"), mapping("1930", "1930", "Andra"))
    assert (result["renamed"], (await chart.rows())["1930"]["account_name"]) == (1, "Andra")

  async def test_reports_each_renamed_account(self, chart: Chart) -> None:
    await chart.has(a1930="Gammalt bankkonto", a1510="Gamla kundfordringar", a2440="Leverantörsskulder")
    result = await chart.sync(
      mapping("1930", "1930", "Företagskonto Swedbank"), mapping("1510", "1510", "Kundfordringar SEK"), mapping("2440", "2440", "Leverantörsskulder")
    )
    assert (result["renamed"], result["renameFailed"]) == (2, 0)
    assert sorted(result["renamedAccounts"], key=lambda renamed: renamed["accountNumber"]) == [
      {"accountNumber": "1510", "from": "Gamla kundfordringar", "to": "Kundfordringar SEK"},
      {"accountNumber": "1930", "from": "Gammalt bankkonto", "to": "Företagskonto Swedbank"},
    ]

  async def test_a_failed_rename_is_counted_and_the_others_land(self, chart: Chart) -> None:
    await chart.has(a1510="Gamla kundfordringar", a1930="Gammalt namn")
    await chart.refuse("UPDATE", "permission denied", "1510")
    result = await chart.sync(mapping("1510", "1510", "Nya kundfordringar"), mapping("1930", "1930", "Nytt namn"))
    assert (result["error"], result["renamed"], result["renameFailed"]) == (None, 1, 1)
    rows = await chart.rows()
    assert (rows["1510"]["account_name"], rows["1930"]["account_name"]) == ("Gamla kundfordringar", "Nytt namn")

  async def test_creates_and_renames_in_one_call(self, chart: Chart) -> None:
    await chart.has(a1930=bas_name("1930"), a1510=bas_name("1510"))
    result = await chart.sync(mapping("1930", "1930", "Huvudkonto"), mapping("1510", "1510", bas_name("1510")), mapping("3010", "3010", "Konsultarvoden"))
    assert (result["error"], result["created"], result["renamed"]) == (None, 1, 1)
    names = {number: row["account_name"] for number, row in (await chart.rows()).items()}
    assert names == {"1510": bas_name("1510"), "1930": "Huvudkonto", "3010": "Konsultarvoden"}


@pytest.mark.asyncio
class TestChunks:
  """Never the whole chart as one statement."""

  async def test_inserts_at_most_a_chunk_per_statement(self, chart: Chart) -> None:
    total = INSERT_CHUNK_SIZE * 2 + 42
    result = await chart.sync(*full_chart(total))
    assert result == {**NOTHING, "created": total}
    assert chart.statements == [INSERT_CHUNK_SIZE, INSERT_CHUNK_SIZE, 42]
    assert len(await chart.rows()) == total

  async def test_a_small_chart_is_one_statement(self, chart: Chart) -> None:
    await chart.sync(*full_chart(3))
    assert chart.statements == [3]

  async def test_counts_only_the_accounts_that_landed(self, chart: Chart) -> None:
    await chart.has(a1930="Den andra importens")
    chart.unseen("1930")
    result = await chart.sync(mapping("1930", "1930", "Företagskonto"), mapping("6110", "6110", "Kontorsmateriel"))
    assert (result["error"], result["created"], chart.statements) == (None, 1, [2])
    assert (await chart.rows())["6110"]["account_name"] == "Kontorsmateriel"

  async def test_stops_at_the_first_failing_statement(self, chart: Chart) -> None:
    await chart.refuse("INSERT", "canceling statement due to statement timeout", str(1000 + INSERT_CHUNK_SIZE))
    result = await chart.sync(*full_chart(INSERT_CHUNK_SIZE * 3))
    assert result["error"] == "canceling statement due to statement timeout"
    # The first stays, the third is never sent.
    assert (result["created"], chart.statements, len(await chart.rows())) == (INSERT_CHUNK_SIZE, [INSERT_CHUNK_SIZE] * 2, INSERT_CHUNK_SIZE)


class TestVatDefaults:
  """What account-vat-treatment.test.ts and the mocks above do not reach."""

  def reviewed(self, treatment: str | None, number: str = "3001", **over: Any) -> dict[str, Any]:
    return mapping(number, number, defaultVatTreatment=treatment, vatTreatmentReviewed=True, **over)

  def test_only_of_a_reviewed_account_that_keeps_its_number(self) -> None:
    unreviewed = mapping("3002", "3002", defaultVatTreatment="reduced_12")
    remapped = self.reviewed("standard_25") | {"sourceAccount": "3999"}
    assert build_sie_vat_defaults([self.reviewed(None), unreviewed, remapped]) == {"3001": {"treatment": None, "rate": None}}

  @pytest.mark.parametrize(
    ("treatment", "message"),
    [("banana", "Invalid VAT treatment for account 3001"), ("reverse_charge_eu_goods", "VAT treatment is not valid for account 3001")],
  )
  def test_refuses_what_is_no_treatment_of_the_account(self, treatment: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
      build_sie_vat_defaults([self.reviewed(treatment)])

  @pytest.mark.asyncio
  async def test_a_refused_treatment_is_the_syncs_error(self, chart: Chart) -> None:
    assert await chart.sync(self.reviewed("banana")) == {**NOTHING, "error": "Invalid VAT treatment for account 3001"}

  @pytest.mark.asyncio
  async def test_are_set_on_an_account_already_there(self, chart: Chart) -> None:
    await chart.has(a3001="Försäljning", a3002="Försäljning 12")
    await chart.sync(self.reviewed("standard_25"), self.reviewed("reduced_12", "3002"), names=False)
    await chart.sync(self.reviewed(None), names=False)
    rows = await chart.rows()
    assert [(rows[n]["default_vat_treatment"], rows[n]["default_vat_rate"]) for n in ("3001", "3002")] == [(None, None), ("reduced_12", Decimal("0.12"))]


def test_the_import_jobs_rows_are_one_per_target_named_by_bas_first() -> None:
  rows = build_sie_account_rows("c", "u", [mapping("1930", "1930", "Eget"), mapping("1931", "1932", "A"), mapping("1933", "1932", "B"), mapping("9100", "")])
  assert [(row["account_number"], row["account_name"]) for row in rows] == [("1930", bas_name("1930")), ("1932", "B")]
  assert {(row["company_id"], row["user_id"], row["plan_type"], row["is_active"]) for row in rows} == {("c", "u", "full_bas", True)}
