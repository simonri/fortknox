"""What an SIE import refuses before anything is archived, queued or booked (port of
src/lib/import/__tests__/sie-job-input.test.ts)."""

import hashlib
from datetime import date
from typing import Any

import pytest
from api.accounts.bas_data import BAS_REFERENCE
from api.common.api_schemas.sie import SIEJobMappingsSchema
from api.common.file_storage import file_storage
from api.common.zod import parse as zod_parse
from api.common.zod import zod_output
from api.sie import service
from api.sie.account_mapper import suggest_mappings
from api.sie.fiscal_year import resolve_sie_fiscal_year
from api.sie.import_jobs import SIEJobValidationError
from api.sie.job_preparation import SNAPSHOT, job_input
from api.sie.job_rpc import as_json
from api.sie.job_validation import validate_sie_accounting_amounts, validate_sie_job_input
from api.sie.parser import parse_sie_file as parse
from api.tests.bookkeeping.sie_jobs import FISCAL_YEAR, SieJob, seed_sie_job
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_fiscal_period, insert_user, seed_company
from api.tests.import_export.sie_files import mapping
from api.tests.import_export.sie_job_kit import admit, job_row, store_checkpoint
from api.tests.import_export.sie_submission import MAPPINGS, OPTIONS, Submitter, submit_untouched
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

YEAR = "#RAR 0 20260101 20261231\n"
CONTENT = '#FLAGGA 0\n#SIETYP 4\n#VER "" "" 20260201 "Unnumbered"\n{\n#TRANS 1930 {} 100\n#TRANS 3001 {} -100\n}'
ON_9999 = CONTENT.replace("3001", "9999")
OPENING_VOUCHER = '#VER A 1 20260101 "Ingående balans"\n{\n#TRANS 1930 {} 100\n#TRANS 2091 {} -100\n}'


def validate(source: str, mappings: list[dict[str, Any]] | None = None, parsed: dict[str, Any] | None = None, **options: Any) -> None:
  validate_sie_job_input(source, parsed or parse(source), MAPPINGS if mappings is None else mappings, {**OPTIONS, **options})


class TestMappings:
  def test_repeated_identical_definitions_are_one(self) -> None:
    parsed = parse('#KONTO 1930 "Bank"\n#KONTO 1930 "Bank"\n#KONTO 3001 "Sales"\n' + CONTENT)
    suggested = suggest_mappings(parsed["accounts"], BAS_REFERENCE)
    assert [row["sourceAccount"] for row in suggested] == ["1930", "1930", "3001"]
    assert [row["sourceAccount"] for row in zod_output(zod_parse(SIEJobMappingsSchema, suggested))] == ["1930", "3001"]

  def test_an_empty_target_is_kept_for_an_account_left_unmapped(self) -> None:
    unmapped = mapping("1930", "", targetName="")
    assert zod_output(zod_parse(SIEJobMappingsSchema, [unmapped])) == [unmapped]

  def test_a_resumed_older_input_keeps_its_duplicates_where_its_checkpoints_have_them(self) -> None:
    unique = [mapping(str(1000 + n), "1930") for n in range(101)]
    accepted = [*unique[:60], unique[0], *unique[60:]]
    digest = "a" * 64
    job = {"file_hash": digest, "manifest": {"input": {"version": 1, "sourceHash": digest, "mappings": accepted, "options": OPTIONS}}}
    resumed = [row["sourceAccount"] for row in job_input(job)["mappings"]]
    assert resumed == [row["sourceAccount"] for row in accepted]
    assert resumed[100:] == ["1099", "1100"]


@pytest.mark.asyncio
class TestSubmission:
  async def test_an_unused_custom_target_reaches_the_worker(self, submit: Submitter) -> None:
    source = YEAR + '#KONTO 9999 "Unused custom account"\n' + CONTENT
    custom = [*MAPPINGS, mapping("9999", "9999", matchType="manual")]
    job = await submit(source, custom)
    assert (job["job_state"], job["file_hash"]) == ("queued", hashlib.sha256(source.encode()).hexdigest())
    assert job["manifest"]["input"]["mappings"] == custom
    assert job["manifest"]["input"]["fiscalYear"] == FISCAL_YEAR
    assert job_input(job)["mappings"] == custom
    assert await file_storage().get(f"sie-files/{submit.s.company_id}/sie-jobs/{job['file_hash']}.se") == source.encode()

  async def test_only_the_used_and_the_companys_own_accounts_are_sealed_on_request(self, submit: Submitter) -> None:
    """#63. 2440 is unused BAS and left out; 9999 is unused but outside BAS and kept."""
    source = YEAR + '#KONTO 9999 "Unused custom account"\n#KONTO 2440 "Unused BAS account"\n' + CONTENT
    chart = [*MAPPINGS, mapping("9999", "9999"), mapping("2440", "2440")]
    job = await submit(source, chart, onlyUsedAccounts=True)
    assert [row["sourceAccount"] for row in job["manifest"]["input"]["mappings"]] == ["1930", "3001", "9999"]
    assert job["manifest"]["input"]["options"]["onlyUsedAccounts"] is True
    # The worker reads the sealed input on every lease, so a resumed preparation creates the same accounts.
    assert [row["sourceAccount"] for row in job_input(job)["mappings"]] == ["1930", "3001", "9999"]

    submit.s = await seed_company(submit.session)
    whole = (await submit(source, chart))["manifest"]["input"]
    assert [row["sourceAccount"] for row in whole["mappings"]] == ["1930", "3001", "9999", "2440"]
    assert "onlyUsedAccounts" not in whole["options"]

  @pytest.mark.parametrize("target", ["0099", "9999"])
  async def test_amounts_on_an_account_outside_the_reports(self, submit: Submitter, target: str) -> None:
    with pytest.raises(SIEJobValidationError) as refused:
      await submit_untouched(YEAR + CONTENT, [MAPPINGS[0], mapping("3001", target)])
    assert refused.value.code == "SIE_IMPORT_UNSUPPORTED_ACCOUNT_CLASS"

  @pytest.mark.parametrize(
    "changes", [{"targetAccount": "1940"}, {"sourceName": "Conflicting name"}, {"defaultVatTreatment": "standard_25", "vatTreatmentReviewed": True}]
  )
  async def test_two_mappings_of_one_account_that_disagree(self, submit: Submitter, changes: dict[str, Any]) -> None:
    with pytest.raises(SIEJobValidationError, match="kontomappning"):
      await submit_untouched(CONTENT, [*MAPPINGS, {**MAPPINGS[0], **changes}])

  @pytest.mark.parametrize("malformed", ['#VER A invalid 20260201 "Damaged voucher"\n{\n#TRANS 1930 {} 10\n#TRANS 3001 {} -10\n}', "#TRANS 1930 {} 10"])
  async def test_a_file_read_only_in_part(self, submit: Submitter, malformed: str) -> None:
    source = f"{YEAR}{CONTENT}\n{malformed}"
    assert len(parse(source)["vouchers"]) == 1
    with pytest.raises(SIEJobValidationError, match=r"^SIE-filen innehåller \d+ tolkningsfel\. Rad \d+: "):
      await submit_untouched(source)

  @pytest.mark.parametrize(
    ("record", "in_voucher"),
    [
      ("#TRANS 1930 {}\n#TRANS 3001 {}", True),
      ('#TRANS 1930 {} not-a-number\n#TRANS 3001 {} ""', True),
      ("#TRANS 1930 {} 100abc\n#TRANS 3001 {} -100abc", True),
      ("#TRANS 1930 {} Infinity\n#TRANS 3001 {} -Infinity", True),
      ("#IB 0 1930\n#IB 0 3001\n#UB -1 1930 100\n#UB -1 2091 -100", False),
      ('#IB 0 1930 ""\n#IB 0 2091 unknown', False),
      ("#UB -1 1930\n#UB -1 2091", False),
      ("#UB -1 1930 100\n#UB -1 2091 -100\n#UB -1 1940 invalid", False),
    ],
  )
  async def test_damaged_amounts_among_those_selected(self, submit: Submitter, record: str, *, in_voucher: bool) -> None:
    source = YEAR + (CONTENT.replace("\n}", f"\n{record}\n}}") if in_voucher else f"{CONTENT}\n{record}")
    parsed = parse(source)
    assert not [issue for issue in parsed["issues"] if issue["severity"] == "error"]
    assert len(parsed["vouchers"][0]["lines"]) == 2
    with pytest.raises(SIEJobValidationError, match="ogiltiga belopp"):
      await submit_untouched(source, importOpeningBalances=True)

  async def test_a_replacement_names_the_import_and_carries_more_than_vouchers(self, submit: Submitter) -> None:
    with pytest.raises(SIEJobValidationError) as refused:
      await submit(YEAR + CONTENT, onExistingPeriod="replace")
    assert refused.value.code == "SIE_IMPORT_VOUCHERS_ONLY_FILE"
    with pytest.raises(SIEJobValidationError, match="Välj den import som ska ersättas"):
      await submit(YEAR + CONTENT + "\n#UB 0 1930 100", onExistingPeriod="replace")

  async def test_a_file_of_only_verifikat_never_replaces_a_year_and_nothing_is_read(self, submit: Submitter) -> None:
    """crm#1049: a card provider's file for a year already imported is appended (sie-voucher-only.test.ts)."""
    replaced = "00000000-0000-4000-8000-000000000001"
    with pytest.raises(SIEJobValidationError) as refused:
      await submit_untouched(YEAR + CONTENT, onExistingPeriod="replace", supersedesImportId=replaced)
    assert refused.value.code == "SIE_IMPORT_VOUCHERS_ONLY_FILE"
    assert refused.value.details is not None
    assert (refused.value.details["existing_import_id"], refused.value.details["vouchers"]) == (replaced, 1)

  async def test_a_year_the_company_lacks_when_none_may_be_created(self, submit: Submitter) -> None:
    source = YEAR.replace("2026", "2024") + CONTENT.replace("20260201", "20240201")
    with pytest.raises(SIEJobValidationError, match=r"^Inget matchande räkenskapsår hittades\.$"):
      await submit(source)
    assert await submit.imports() == 0
    job = await submit(source, createFiscalPeriod=True)
    created = await submit.session.execute(text("SELECT period_start FROM fiscal_periods WHERE id = :p"), {"p": job["fiscal_period_id"]})
    assert created.scalar_one() == date(2024, 1, 1)

  async def test_an_archived_object_that_differs_is_never_overwritten(self, submit: Submitter) -> None:
    source = YEAR + CONTENT
    key = f"sie-files/{submit.s.company_id}/sie-jobs/{hashlib.sha256(source.encode()).hexdigest()}.se"
    await file_storage().put(key, b"another file", "text/plain")
    with pytest.raises(RuntimeError, match=r"^SIE-filen kunde inte arkiveras\.$"):
      await submit(source)
    assert await file_storage().get(key) == b"another file"
    assert await submit.imports() == 0

  async def test_a_running_import_answers_with_its_application_code(self, submit: Submitter) -> None:
    await submit(YEAR + CONTENT)
    with pytest.raises(Exception, match="unfinished") as refused:
      await submit(YEAR + CONTENT + "\n")
    assert getattr(refused.value, "code", None) == "SIE_IMPORT_UNFINISHED"

  async def test_the_arrival_points_at_the_archived_file(self, submit: Submitter) -> None:
    source = YEAR + CONTENT
    job = await submit(source)
    columns = "source, source_ref, source_meta, original_path, original_sha256, original_size, fetched_by"
    rows = await submit.session.execute(text(f"SELECT {columns} FROM arrivals WHERE company_id = :c"), {"c": submit.s.company_id})
    arrival = rows.mappings().one()
    assert (arrival["source"], arrival["source_ref"]) == ("sie", str(job["id"]))
    assert arrival["fetched_by"] == {"type": "user", "user_id": str(submit.s.user_id)}
    assert (arrival["source_meta"]["via"], arrival["source_meta"]["original_format"]) == ("app", "provided_text")
    assert (arrival["original_path"], arrival["original_sha256"]) == (job["manifest"]["file_storage_path"], job["file_hash"])
    assert arrival["original_size"] == len(source.encode())


class TestValidation:
  def test_takes_a_year_of_more_than_50_000_vouchers_and_names_the_count_past_the_limit(self) -> None:
    """2026-11-10: a provider migration was refused for years of 50 000 to 113 000 vouchers at a limit of 50 000, while
    the job works in chunks of 200 either way."""
    parsed = parse(YEAR + CONTENT)
    [voucher] = parsed["vouchers"]
    validate(YEAR + CONTENT, parsed={**parsed, "vouchers": [voucher] * 113_000})
    with pytest.raises(SIEJobValidationError) as refused:
      validate(YEAR + CONTENT, parsed={**parsed, "vouchers": [voucher] * 150_001})
    message = str(refused.value).replace("\u00a0", " ")
    assert message == (
      "SIE-filen har 150 001 verifikationer, fler än de 150 000 som en import tar emot. "
      + "Hör av dig till supporten, så hjälper vi dig att få in räkenskapsåret."
    )

  def test_a_voucher_without_lines_may_lie_outside_the_year(self) -> None:
    """One voucher of only #BTRANS, dated the year before, refused the same file three times (reported 2026-09-16)."""
    validate(YEAR + CONTENT + '\n#VER "LESSLIE" 2 20250102 "Tomt verifikat"\n{\n#BTRANS 1930 {} 100 20250102\n}')

  def test_a_voucher_with_lines_may_not(self) -> None:
    source = YEAR + CONTENT + '\n#VER "LESSLIE" 3 20250102 "Fel år"\n{\n#TRANS 1930 {} 100\n#TRANS 3001 {} -100\n}'
    with pytest.raises(SIEJobValidationError) as refused:
      validate(source)
    assert str(refused.value) == "SIE-verifikation LESSLIE3 (2025-01-02) ligger utanför räkenskapsåret."

  def test_a_voucher_larger_than_an_entry_may_be(self) -> None:
    parsed = parse(YEAR + CONTENT)
    parsed["vouchers"][0]["lines"] = parsed["vouchers"][0]["lines"][:1] * 2001
    with pytest.raises(SIEJobValidationError, match="2 000 rader"):
      validate(YEAR + CONTENT, parsed=parsed)

  @pytest.mark.parametrize("record", ["#IB 0", "#UB 0", "#RES 0"])
  def test_a_balance_on_a_target_outside_the_reports(self, record: str) -> None:
    with pytest.raises(SIEJobValidationError, match="1000-8999"):
      validate(f"{YEAR}{CONTENT}\n{record} 9999 100", [*MAPPINGS, mapping("9999", "9999")], importOpeningBalances=True)

  def test_an_opening_balance_derived_from_last_year_on_such_a_target(self) -> None:
    with pytest.raises(SIEJobValidationError, match="1000-8999"):
      validate(
        YEAR + "#UB -1 1930 100\n#UB -1 2091 -100",
        [mapping("1930", "9999"), mapping("2091", "2091")],
        importTransactions=False,
        importOpeningBalances=True,
      )

  def test_a_source_outside_bas_may_be_mapped_into_the_reports(self) -> None:
    validate(YEAR + ON_9999, [MAPPINGS[0], mapping("9999", "3001")])

  def test_postings_that_offset_are_not_an_unused_definition(self) -> None:
    source = YEAR + CONTENT + '\n#VER A 2 20260202 "Internal"\n{\n#TRANS 9999 {} 100\n#TRANS 9999 {} -100\n}'
    with pytest.raises(SIEJobValidationError, match="1000-8999"):
      validate(source, [*MAPPINGS, mapping("9999", "9999")])

  def test_zero_balances_and_vouchers_not_selected_may_be_on_a_custom_definition(self) -> None:
    source = YEAR + ON_9999 + "\n#IB 0 9999 0\n#UB 0 9999 0\n#RES 0 9999 0"
    validate(source, [MAPPINGS[0], mapping("9999", "9999")], importTransactions=False, importOpeningBalances=True)

  def test_damaged_history_beside_corrected_postings_is_allowed(self) -> None:
    rows = ["#BTRANS 1930 {} 99", "#BTRANS 1930 {}", "#RTRANS 1930 {}", '#RTRANS 1930 {} "100,00"', '#TRANS 1930 {} "100,00"']
    balances = "\n#IB -1 1930\n#IB 0 1930\n#UB -1 1930\n#UB 0 1930\n#RES 0 3001"
    source = YEAR + CONTENT.replace("#TRANS 1930 {} 100", "\n".join(rows)) + balances
    [voucher] = parse(source)["vouchers"]
    assert [line["amount"] for line in voucher["lines"]] == [100, -100]
    assert [line["amount"] for line in voucher["corrections"]["added"]] == [100]
    validate(source)

  def test_a_damaged_ub_does_not_matter_when_an_ib_or_an_opening_voucher_comes_first(self) -> None:
    validate(YEAR + CONTENT + "\n#IB 0 1930 0\n#UB -1 1930", importOpeningBalances=True)
    # 2091 is the voucher's other side, so it needs its target too.
    validate(f"{YEAR}#UB -1 1930\n{OPENING_VOUCHER}", [*MAPPINGS, mapping("2091", "2091")], importOpeningBalances=True)

  def test_damaged_lines_that_could_change_which_opening_balance_is_used(self) -> None:
    source = YEAR + '#UB -1 1930 100\n#UB -1 2091 -100\n#VER A 1 20260101 "Ingående balans"\n{\n#TRANS 1930 {}\n#TRANS 2091 {}\n}'
    with pytest.raises(SIEJobValidationError, match="ogiltiga belopp"):
      validate(source, importOpeningBalances=True, importTransactions=False)

  @pytest.mark.parametrize("record", ["#UB 0 1930", "#RES 0 3001 invalid", "#IB 0 1930\n#UB 0 1930 100", "#UB -1 1930\n#UB 0 1930 100"])
  def test_the_amounts_a_migration_adjustment_needs(self, record: str) -> None:
    parsed = parse(f"{YEAR}{CONTENT}\n{record}")
    validate(CONTENT, parsed=parsed)
    with pytest.raises(SIEJobValidationError, match="ogiltiga belopp"):
      self.adjustment(parsed, {"1930": "1930", "3001": "3001"}, import_transactions=True)

  @staticmethod
  def adjustment(parsed: dict[str, Any], accounts: dict[str, str], *, import_transactions: bool = False) -> None:
    validate_sie_accounting_amounts(parsed, accounts, import_transactions=import_transactions, import_opening_balances=False, migration_adjustment=True)

  def test_an_adjustment_follows_the_class_of_the_target(self) -> None:
    accounts = {"9001": "1930", "9002": "3001"}
    for record in ("#UB 0 9001", "#RES 0 9002"):
      with pytest.raises(SIEJobValidationError, match="ogiltiga belopp"):
        self.adjustment(parse(record), accounts)
    self.adjustment(parse("#UB 0 9002\n#RES 0 9001\n#UB -1 9001"), accounts)
    self.adjustment(parse("#IB 0 1930"), {"1930": "1930"})

  @pytest.mark.parametrize(
    ("source", "options", "message"),
    [
      ("", {}, "SIE-filen måste vara högst 50 MB och får inte vara tom."),
      (CONTENT, {}, "SIE-filen saknar räkenskapsår."),
      (YEAR + CONTENT, {"importTransactions": False}, "Välj vad som ska importeras."),
      (YEAR + "#VER A 1 20260201 Sale", {}, "Filens verifikationer kunde inte tolkas."),
    ],
  )
  def test_a_file_or_a_choice_with_nothing_to_import(self, source: str, options: dict[str, Any], message: str) -> None:
    parsed = {**parse(source or YEAR), "issues": []}
    with pytest.raises(SIEJobValidationError) as refused:
      validate(source, parsed={**parsed, "vouchers": []} if message.startswith("Filens") else parsed, **options)
    assert str(refused.value) == message

  @pytest.mark.parametrize(
    ("mappings", "message"),
    [
      ([mapping("2440", "2440")], "Kontomappningarna täcker inga konton i SIE-filen."),
      ([*MAPPINGS, mapping("2440", "24400")], "Alla målkonton måste vara giltiga kontonummer."),
    ],
  )
  def test_a_mapping_no_job_can_use(self, mappings: list[dict[str, Any]], message: str) -> None:
    with pytest.raises(SIEJobValidationError) as refused:
      validate(YEAR + CONTENT, mappings)
    assert str(refused.value) == message

  def test_an_account_with_amounts_and_no_target_is_named(self) -> None:
    with pytest.raises(SIEJobValidationError) as refused:
      validate(YEAR + '#KONTO 3001 "Försäljning"\n' + CONTENT, [MAPPINGS[0]])
    assert refused.value.code == "SIE_IMPORT_UNMAPPED_ACCOUNTS"
    assert str(refused.value).startswith("Ett konto med belopp i SIE-filen saknar målkonto: 3001 Försäljning (1 verifikation, till exempel ")
    assert refused.value.details is not None
    [named] = refused.value.details["accounts_without_target"]
    assert (named["account"], named["vouchers"], named["opening_balance"]) == ("3001", 1, 0)
    assert refused.value.details["accounts_without_target_count"] == 1


@pytest.mark.asyncio
class TestPreparation:
  """The worker asks again, whatever an earlier version of the code let through."""

  @staticmethod
  async def claimed(session: AsyncSession, source: str, mappings: list[dict[str, Any]], snapshot: dict[str, Any] | None = None, **manifest: Any) -> SieJob:
    """A claimed job of the archived `source`, whose snapshot and progress are as given."""
    job = await seed_sie_job(session)
    digest = hashlib.sha256(source.encode()).hexdigest()
    path = f"{job.s.company_id}/sie-jobs/{digest}.se"
    await file_storage().put(f"sie-files/{path}", source.encode(), "text/plain")
    given = {"version": 1, "sourceHash": digest, "mappings": mappings, "options": OPTIONS, "fiscalYear": FISCAL_YEAR}
    await admit(job, {"input": given, "file_storage_path": path}, digest)
    await job.claimed()
    if snapshot is not None:
      parsed = parse(source)
      root = {"parsed": {**parsed, "vouchers": []}, "voucherGroups": 0, "metadataGroups": 0, "hasCurrentYearIb": False, "sourceSeries": ["A"], **snapshot}
      await store_checkpoint(job, SNAPSHOT, root)
      if root["voucherGroups"]:
        await store_checkpoint(job, SNAPSHOT + 1, parsed["vouchers"])
      state = {"snapshotComplete": True, "metadataComplete": True, "effectiveOpeningBalances": [], **manifest}
      await session.execute(text("UPDATE sie_imports SET manifest = manifest || CAST(:m AS jsonb) WHERE id = :i"), {"m": as_json(state), "i": job.id})
    return job

  @staticmethod
  def totals(*movements: list[Any], unmapped: int = 0) -> dict[str, Any]:
    counts = {"empty": 0, "unbalanced": 0, "unmapped": unmapped, "singleLine": 0, "total": unmapped}
    return {"entries": 1, "movements": movements, "skippedSample": [], "skippedCounts": counts}

  @staticmethod
  async def refused(job: SieJob, message: str) -> SIEJobValidationError:
    """The refusal of the preparation, which has written nothing."""
    before = await job_row(job)
    with pytest.raises(SIEJobValidationError, match=message) as refusal:
      await service.prepare_sie_job(job.session, before, float("inf"))
    after = await job_row(job)
    assert (after["manifest"], after["job_phase"]) == (before["manifest"], "prepare")
    prepared = await job.session.execute(text("SELECT count(*) FROM sie_import_chunks WHERE import_id = :i AND phase <> 'prepare'"), {"i": job.id})
    assert prepared.scalar_one() == 0
    return refusal.value

  @pytest.mark.parametrize("stage", ["new", "snapshot", "prepared"])
  async def test_an_unsupported_target_is_refused_at_every_stage(self, session: AsyncSession, stage: str) -> None:
    prepared = stage == "prepared"
    snapshot = None if stage == "new" else {"voucherGroups": 1, "openingBalanceVoucherCandidate": False}
    progress = {"preparedGroups": int(prepared), "preparationTotals": self.totals(*([["9999", -100]] if prepared else []))}
    job = await self.claimed(session, YEAR + ON_9999, [MAPPINGS[0], mapping("9999", "9999")], snapshot, **progress)
    assert (await self.refused(job, "1000-8999")).code == "SIE_IMPORT_UNSUPPORTED_ACCOUNT_CLASS"

  @pytest.mark.parametrize("snapshot", [{"openingBalanceVoucherCandidate": False}, {}], ids=["current", "older"])
  async def test_an_adjustments_amounts_are_checked_before_any_prepared_entry_can_run(self, session: AsyncSession, snapshot: dict[str, Any]) -> None:
    job = await self.claimed(session, YEAR + CONTENT + "\n#UB 0 1930 invalid", MAPPINGS, snapshot, preparationTotals=self.totals(unmapped=1))
    await self.refused(job, "ogiltiga belopp")

  async def test_an_older_snapshot_still_lets_an_opening_voucher_come_first(self, session: AsyncSession) -> None:
    source = f"{YEAR}#UB -1 1930 invalid\n#UB 0 1930 0\n{OPENING_VOUCHER}"
    job = await self.claimed(session, source, MAPPINGS, {}, preparedChunks=1, preparationTotals=self.totals(unmapped=1))
    # What the seal expects the first voucher chunk to be.
    await service.save_sie_import_chunk(session, job.s.company_id, job.id, job.worker, job.attempt, "vouchers", 0, [job.voucher(1, "A", 1)])
    await session.execute(text("UPDATE sie_imports SET prepared_through = 1 WHERE id = :i"), {"i": job.id})
    assert await service.prepare_sie_job(session, await job_row(job), float("inf")) is True


@pytest.mark.asyncio
class TestFiscalYear:
  """SIE 4I may leave #RAR out."""

  # Fortnox's "Kundfakturor och inbetalningar" export: verifikat over several years, which no company year can contain.
  MULTI_YEAR = (
    '#FLAGGA 0\n#SIETYP 4\n#PROGRAM "Fortnox" 3.62\n#VER B 1 20200115 "Kundfaktura"\n{\n#TRANS 1510 {} 125\n#TRANS 3001 {} -125\n}\n'
    + '#VER C 1 20261103 "Inbetalning"\n{\n#TRANS 1930 {} 125\n#TRANS 1510 {} -125\n}'
  )

  @staticmethod
  async def resolve(session: AsyncSession, source: str, *years: tuple[date, date]) -> dict[str, Any]:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    await insert_company_member(session, company_id, user_id, "owner")
    for start, end in years:
      await insert_fiscal_period(session, user_id, company_id, period_start=start, period_end=end, name=start.isoformat())
    parsed = parse(source)
    await resolve_sie_fiscal_year(session, company_id, parsed)
    return parsed

  @staticmethod
  def calendar(year: int) -> tuple[date, date]:
    return date(year, 1, 1), date(year, 12, 31)

  async def test_takes_the_one_year_that_contains_the_file(self, session: AsyncSession) -> None:
    parsed = await self.resolve(session, CONTENT, self.calendar(2026))
    assert parsed["vouchers"][0]["numberOmitted"] is True
    assert parsed["stats"]["fiscalYearStart"] == "2026-01-01"
    validate(CONTENT, parsed=parsed)

  async def test_refuses_two_years_that_contain_it(self, session: AsyncSession) -> None:
    await session.execute(text("ALTER TABLE fiscal_periods DROP CONSTRAINT no_overlapping_fiscal_periods"))
    with pytest.raises(SIEJobValidationError, match="saknar #RAR"):
      await self.resolve(session, CONTENT, self.calendar(2026), (date(2025, 7, 1), date(2026, 6, 30)))

  @pytest.mark.parametrize("held", [(2020, 2026), ()])
  async def test_names_a_file_over_several_years_as_a_partial_export(self, session: AsyncSession, held: tuple[int, ...]) -> None:
    with pytest.raises(SIEJobValidationError) as refused:
      await self.resolve(session, self.MULTI_YEAR, *map(self.calendar, held))
    message = str(refused.value)
    assert "över mer än ett räkenskapsår (2020-01-15 till 2026-11-03)" in message
    assert "Exportera i stället hela bokföringen som SIE typ 4, en fil per räkenskapsår" in message
    assert "Skapa ett räkenskapsår" not in message

  async def test_asks_for_a_year_when_the_dates_fit_one(self, session: AsyncSession) -> None:
    with pytest.raises(SIEJobValidationError, match=r"saknar #RAR.*Skapa ett räkenskapsår som omfattar filens datum \(2026-02-01 till 2026-02-01\) först\."):
      await self.resolve(session, CONTENT)

  async def test_takes_an_extended_first_year(self, session: AsyncSession) -> None:
    late = '\n#VER "" "" 20261220 "Late"\n{\n#TRANS 1930 {} 50\n#TRANS 3001 {} -50\n}'
    parsed = await self.resolve(session, CONTENT.replace("20260201", "20250715") + late, (date(2025, 7, 1), date(2026, 12, 31)))
    assert (parsed["stats"]["fiscalYearStart"], parsed["stats"]["fiscalYearEnd"]) == ("2025-07-01", "2026-12-31")
