"""Ports of src/app/api/reports/vat-declaration/rc-basis-gaps/__tests__/{fix,fix.engine-input}.test.ts. The verifikat, the
kontoplan and the declaration of the corrected lines are read from the database; the storno service is replaced where the TS mocked
it, and left to post the correction in the first test."""

import json
from collections.abc import Callable, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any, NamedTuple
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from api.bookkeeping import storno_service
from api.bookkeeping.service import (
  AccountsNotInChartError,
  BookkeepingDatabaseError,
  CannotCorrectNonPostedError,
  CorrectionChainTooDeepError,
  EntryAlreadyReversedError,
)
from api.common.errors import entry_for
from api.dimensions.service import MandatoryDimensionMissingError
from api.reports.rc_basis_gaps import find_rc_basis_gaps
from api.reports.vat_declaration import calculate_vat_declaration, rutor_from_totals
from api.reports.vat_declaration_checks import run_vat_declaration_checks
from api.reports.vat_filing_gate import rc_basis_totals_by_rate, with_rc_basis_gap_findings
from api.reports.vat_revenue_accounts import fetch_dynamic_vat_accounts
from api.settings import settings
from api.tests.banking.conftest import refuse
from api.tests.fixtures.engine_input import event_links_of, record_engine_call, without_event_links
from api.tests.reports.conftest import Books
from sqlalchemy import text

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("accounted_sql")]

FIX = "/reports/vat-declaration/rc-basis-gaps/fix"
EU_SERVICE = {"supplierType": "eu_business", "supplyType": "service"}
EU_GOODS = {"supplierType": "eu_business", "supplyType": "goods"}
FIXTURE: list[dict[str, Any]] = json.loads((Path(__file__).parent / "rc_basis_fix.engine-input.json").read_text())

type Line = tuple[str, float, float]


def debit(account: str, amount: float) -> Line:
  return account, amount, 0


def credit(account: str, amount: float) -> Line:
  return account, 0, amount


def fiktiv_moms(account: str, amount: float) -> tuple[Line, Line]:
  return debit("2645", amount), credit(account, amount)


HOSTING = (debit("6540", 10000), *fiktiv_moms("2614", 2500), credit("2440", 10000))
TWO_RATES = (debit("4010", 1000), debit("4011", 500), *fiktiv_moms("2614", 250), *fiktiv_moms("2624", 60), credit("2440", 1500))


def answer(res: httpx.Response) -> tuple[int, str, dict[str, Any]]:
  error = res.json()["error"]
  return res.status_code, error["code"], error


@pytest.fixture
def correct(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  made = AsyncMock(return_value={"reversal": {"id": "rev-1"}, "corrected": {"id": "cor-1"}})
  monkeypatch.setattr(storno_service, "correct_entry", made)
  return made


class Declared(NamedTuple):
  gaps: list[dict[str, Any]]
  rutor: dict[str, Any]


class Door:
  """A verifikat of October 2026, the fix asked for it, and what the momsdeklaration says of its lines."""

  def __init__(self, client: httpx.AsyncClient, books: Books, correct: AsyncMock) -> None:
    self.client, self.books, self.correct = client, books, correct
    self._year = 2000

  async def fix(self, lines: Sequence[Line], body: dict[str, Any] | None = None, **columns: Any) -> httpx.Response:
    entry_id = await self.books.verifikat("2026-10-05", *lines, **columns)
    return await self.client.post(FIX, json={"entryId": entry_id, **(body or EU_SERVICE)})

  def corrected(self) -> list[Line]:
    assert self.correct.await_args is not None
    return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in self.correct.await_args.args[4]]

  async def declared(self, lines: Sequence[Line]) -> Declared:
    """These lines as the only verifikat of a month."""
    self._year += 1
    await self.books.verifikat(f"{self._year}-10-05", *lines)
    period = (self.books.session, self.books.company_id, "monthly", self._year, 10)
    return Declared(await find_rc_basis_gaps(*period), (await calculate_vat_declaration(*period))["rutor"])


@pytest.fixture
def door(client: httpx.AsyncClient, books: Books, correct: AsyncMock) -> Door:
  return Door(client, books, correct)


async def test_posts_the_storno_and_the_corrected_verifikat_with_its_basis_pair(client: httpx.AsyncClient, books: Books) -> None:
  await books.settings(accounting_method="accrual")
  await books.session.execute(text("UPDATE chart_of_accounts SET is_active = true WHERE company_id = :c"), {"c": books.company_id})
  have = set((await books.session.execute(text("SELECT account_number FROM chart_of_accounts WHERE company_id = :c"), {"c": books.company_id})).scalars())
  await books.accounts(**{f"k{number}": number for number in ("6540", "2645", "2614", "2440", "4535", "4598") if number not in have})
  # A number the series has not reached: the row went past the counter.
  entry_id = await books.verifikat("2026-05-20", *HOSTING, voucher_number=50)
  res = await client.post(FIX, json={"entryId": entry_id, **EU_SERVICE})
  assert res.status_code == 200, res.text
  data = res.json()["data"]
  assert data["basis"] == [{"rate": 0.25, "account": "4535", "amount": 10000}]
  rows = await books.session.execute(
    text("""
      SELECT e.id::text, e.status, l.account_number, l.debit_amount, l.credit_amount FROM journal_entries e
      JOIN journal_entry_lines l ON l.journal_entry_id = e.id WHERE e.company_id = :c ORDER BY l.account_number
    """),
    {"c": books.company_id},
  )
  entries: dict[str, list[Any]] = {}
  for row in rows:
    entries.setdefault(row.id, [row.status]).append((row.account_number, int(row.debit_amount), int(row.credit_amount)))
  assert entries[entry_id][0] == "reversed"
  assert entries[data["reversalId"]][1:] == [("2440", 10000, 0), ("2614", 2500, 0), ("2645", 0, 2500), ("6540", 0, 10000)]
  assert entries[data["correctedId"]] == [
    "posted",
    ("2440", 0, 10000),
    ("2614", 0, 2500),
    ("2645", 2500, 0),
    ("4535", 10000, 0),
    ("4598", 0, 10000),
    ("6540", 10000, 0),
  ]
  assert await find_rc_basis_gaps(books.session, books.company_id, "monthly", 2026, 5) == []


class TestDoor:
  async def test_returns_401_when_unauthenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.post(FIX, json={"entryId": str(uuid4()), **EU_SERVICE})).status_code == 401

  async def test_returns_403_for_a_viewer_role_member(self, door: Door) -> None:
    await door.books.role("viewer")
    assert (await door.fix(HOSTING)).status_code == 403
    door.correct.assert_not_awaited()

  async def test_returns_400_for_an_invalid_body(self, door: Door) -> None:
    assert (await door.fix(HOSTING, {**EU_SERVICE, "supplierType": "martian_business"})).status_code == 400

  async def test_returns_404_when_the_entry_does_not_exist_in_the_company(self, door: Door) -> None:
    res = await door.client.post(FIX, json={"entryId": str(uuid4()), **EU_SERVICE})
    assert answer(res)[:2] == (404, "JOURNAL_ENTRY_NOT_FOUND")
    draft = await door.fix(HOSTING, status="draft")
    assert answer(draft)[:2] == (404, "JOURNAL_ENTRY_NOT_FOUND")
    assert draft.json()["error"]["details"]["reason"] == "entry is draft, expected posted"

  async def test_refuses_a_momsredovisning_verifikat_with_nothing_written(self, door: Door) -> None:
    settlement = (debit("2611", 1000), *fiktiv_moms("2614", 250), credit("2650", 1000))
    status, code, error = answer(await door.fix(settlement, source_type="vat_settlement"))
    assert (status, code, error["details"]["reason"]) == (409, "VAT_RC_BASIS_NOTHING_MISSING", "vat_settlement")
    assert error["message"].startswith("Verifikationen är en momsredovisning")
    door.correct.assert_not_awaited()

  async def test_corrects_a_posted_entry_with_missing_basis_lines(self, door: Door) -> None:
    res = await door.fix(HOSTING)
    assert res.json()["data"] == {"reversalId": "rev-1", "correctedId": "cor-1", "basis": [{"rate": 0.25, "account": "4535", "amount": 10000}]}
    # The route reads the verifikat's own lines without an order, as Accounted's did; the basis pair comes after them.
    *own, basis, counter = door.corrected()
    assert sorted(own) == sorted(HOSTING)
    assert (basis, counter) == (debit("4535", 10000), credit("4598", 10000))

  async def test_refuses_goods_from_outside_the_eu_as_import_vat_with_a_400_booking_nothing(self, door: Door) -> None:
    status, code, error = answer(await door.fix(HOSTING, {"supplierType": "non_eu_business", "supplyType": "goods"}))
    assert (status, code) == (400, "VALIDATION_ERROR")
    assert "hanteras som import" in error["message"]
    door.correct.assert_not_awaited()

  async def test_answers_a_row_whose_verifikat_is_already_corrected_with_nothing_to_correct_not_with_not_found(self, door: Door) -> None:
    status, code, error = answer(await door.fix(HOSTING, status="reversed"))
    assert (status, code) == (409, "VAT_RC_BASIS_NOTHING_MISSING")
    assert "redan rättats med storno" in error["message"]
    door.correct.assert_not_awaited()

  async def test_keeps_every_dimension_of_the_original_lines_on_the_corrected_entry(self, door: Door) -> None:
    bag = {"1": "KS01", "2": "AVD3", "6": "P001", "7": "ANST9", "20": "KUND42"}
    assert (await door.fix(HOSTING, dimensions=bag)).status_code == 200
    assert door.correct.await_args is not None
    lines = door.correct.await_args.args[4]
    assert [line.get("dimensions") for line in lines] == [bag, bag, bag, bag, None, None]


class TestRefusalsOfTheStornoService:
  """They keep their own code and sentence, not a calculation failure."""

  @pytest.mark.parametrize(
    ("cause", "sentence"),
    [
      ('Cannot write to locked/closed fiscal period "2026" (is_closed=f, locked_at=2026-10-01)', "Perioden är låst"),
      (
        "Bokföringen är låst t.o.m. 2026-09-30. Kan inte skapa verifikation med datum 2026-09-05.",
        "Bokföringen är låst t.o.m. 2026-09-30",
      ),
    ],
  )
  async def test_a_lock_is_a_400_period_locked_with_its_own_sentence(self, door: Door, cause: str, sentence: str) -> None:
    door.correct.side_effect = BookkeepingDatabaseError("create_reversal_entry", cause)
    status, code, error = answer(await door.fix(HOSTING))
    assert (status, code) == (400, "PERIOD_LOCKED")
    assert error["message"].startswith(sentence)
    assert error["message_en"] == entry_for("PERIOD_LOCKED").message_en
    assert error["message_en"].startswith("Period is locked or closed")

  async def test_a_correction_chain_too_deep_names_the_depth_and_the_root_verifikat(self, door: Door) -> None:
    door.correct.side_effect = CorrectionChainTooDeepError(3, "A-1")
    status, code, error = answer(await door.fix(HOSTING))
    assert (status, code) == (409, "CORRECTION_CHAIN_TOO_DEEP")
    assert error["message"].startswith("Kedjan är redan 3 nivåer djup (ursprungsverifikat A-1)")
    assert error["message_en"] == entry_for("CORRECTION_CHAIN_TOO_DEEP").message_en
    assert error["details"] == {"depth": 3, "chainRootVoucher": "A-1"}

  async def test_a_deactivated_account_names_the_accounts_to_activate(self, door: Door) -> None:
    door.correct.side_effect = AccountsNotInChartError(["4535"])
    status, code, error = answer(await door.fix(HOSTING))
    assert (status, code, error["message"]) == (400, "ACCOUNTS_NOT_IN_CHART", "Följande konton behöver aktiveras: 4535")
    assert error["message_en"] == entry_for("ACCOUNTS_NOT_IN_CHART").message_en
    assert error["details"] == {"account_numbers": ["4535"]}

  async def test_a_required_dimension_names_the_account_and_the_dimension(self, door: Door) -> None:
    violations = [{"account_number": "4535", "sie_dim_no": "6", "dimension_name": "Projekt"}]
    door.correct.side_effect = MandatoryDimensionMissingError(violations)  # type: ignore[arg-type]
    status, code, error = answer(await door.fix(HOSTING))
    assert (status, code) == (400, "MANDATORY_DIMENSION_MISSING")
    assert error["message"] == "Konto 4535 kräver Projekt: välj ett värde innan bokföring."
    assert error["details"] == {"violations": violations}

  @pytest.mark.parametrize("refusal", [EntryAlreadyReversedError, lambda: CannotCorrectNonPostedError("reversed")])
  async def test_answers_the_loser_of_a_concurrent_click_as_already_corrected(self, door: Door, refusal: Callable[[], Exception]) -> None:
    door.correct.side_effect = refusal()
    status, code, error = answer(await door.fix(HOSTING))
    assert (status, code, error["details"]["reason"]) == (409, "VAT_RC_BASIS_NOTHING_MISSING", "reversed")
    assert "redan rättats med storno" in error["message"]
    assert "already been reversed" in error["message_en"]

  async def test_a_verifikat_that_is_not_posted_for_another_reason_keeps_its_own_refusal(self, door: Door) -> None:
    door.correct.side_effect = CannotCorrectNonPostedError("cancelled")
    status, code, error = answer(await door.fix(HOSTING))
    assert (status, code, error["message"]) == (400, "CANNOT_CORRECT_NON_POSTED", "Endast bokförda verifikationer kan rättas.")

  async def test_an_unexpected_database_failure_stays_a_500_as_a_failed_save(self, door: Door) -> None:
    door.correct.side_effect = BookkeepingDatabaseError("create_reversal_entry", "connection reset")
    assert answer(await door.fix(HOSTING))[:2] == (500, "BOOKKEEPING_DATABASE_ERROR")


WHOLE_PAIR = (debit("4535", 1000), credit("4598", 1000))
PARTLY_REPORTED = (debit("4056", 600), debit("6540", 400), *fiktiv_moms("2614", 250), credit("1930", 1000))
WITHOUT_RATE = (debit("4056", 1000), *fiktiv_moms("2614", 250), credit("1930", 1000))


@pytest.mark.parametrize(
  ("lines", "rate", "findings", "message"),
  [
    (PARTLY_REPORTED, None, [("RC_BASIS_MISSING", "ERROR")], ""),
    ((*PARTLY_REPORTED, debit("4535", 400), credit("4598", 400)), None, [], ""),
    # The whole basis on top, as the route booked before crm#1096, puts 600 kr of the purchase in ruta 20-24 twice.
    ((*PARTLY_REPORTED, *WHOLE_PAIR), None, [("RC_OUTPUT_MISSING", "ERROR")], ""),
    (WITHOUT_RATE, 0, [("RC_BASIS_MISSING", "ERROR")], "ingen Standard moms på 25, 12 eller 6 %"),
    ((*WITHOUT_RATE, *WHOLE_PAIR), 0, [("RC_OUTPUT_MISSING", "ERROR")], "ingen Standard moms på 25, 12 eller 6 %"),
    (WITHOUT_RATE, 0.25, [], ""),
    ((*TWO_RATES, debit("4515", 1000), credit("4598", 1000), debit("4516", 500), credit("4598", 500)), None, [], ""),
  ],
)
async def test_what_the_filing_gate_finds_in_the_lines_before_and_after_the_fix(
  door: Door, lines: Sequence[Line], rate: float | None, findings: list[tuple[str, str]], message: str
) -> None:
  await door.books.momskod("4056", "reverse_charge_eu_goods", rate)
  gaps, _ = await door.declared(lines)
  totals: dict[str, dict[str, Decimal]] = {}
  for account, debited, credited in lines:
    total = totals.setdefault(account, {"debit": Decimal(0), "credit": Decimal(0)})
    total["debit"] += Decimal(str(debited))
    total["credit"] += Decimal(str(credited))
  dynamic = await fetch_dynamic_vat_accounts(door.books.session, door.books.company_id)
  rutor = rutor_from_totals(totals, dynamic)
  evidence = {"rutor": rutor, "rcBasisByRate": rc_basis_totals_by_rate(totals, dynamic)}
  checks = run_vat_declaration_checks(rutor, totals)
  found = with_rc_basis_gap_findings(checks, {"status": "scanned", "gapCount": len(gaps)}, evidence)
  assert [(finding["code"], finding["status"]) for finding in found] == findings
  assert all(message in finding["message"] for finding in found)


class TestOnlyTheMissingBasis:
  """crm#1096: the worklist row is a snapshot, so the route reads the verifikat again and adds only what is missing."""

  async def test_adds_only_the_shortfall_a_cost_line_whose_momskod_reports_ruta_20_24_leaves(self, door: Door) -> None:
    await door.books.momskod("4056", "reverse_charge_eu_goods")
    original = (debit("4056", 600), debit("6540", 400), *fiktiv_moms("2614", 250), credit("1930", 1000))
    before = await door.declared(original)
    assert [(gap["expectedBasisAmount"], gap["missingBasisAmount"]) for gap in before.gaps] == [(1000, 400)]
    res = await door.fix(original)
    assert res.json()["data"]["basis"] == [{"rate": 0.25, "account": "4535", "amount": 400}]
    after = await door.declared(door.corrected())
    assert after.gaps == []
    assert [after.rutor[ruta] for ruta in ("ruta20", "ruta21", "ruta30")] == [600, 400, 250]

  async def test_refuses_a_stale_row_whose_verifikat_already_reports_the_whole_basis(self, door: Door) -> None:
    await door.books.momskod("6550", "reverse_charge_eu_services")
    original = (debit("6550", 1000), *fiktiv_moms("2614", 250), credit("1930", 1000))
    assert (await door.declared(original)).gaps == []
    status, code, error = answer(await door.fix(original))
    assert (status, code) == (409, "VAT_RC_BASIS_NOTHING_MISSING")
    assert "redan hela basbeloppet" in error["message"]
    assert error["details"]["rates"][0]["reportedBasisAmount"] == 1000
    door.correct.assert_not_awaited()

  async def test_says_so_when_the_verifikat_has_no_fiktiv_moms_that_needs_a_basis(self, door: Door) -> None:
    status, code, error = answer(await door.fix((debit("4010", 1000), debit("2641", 250), credit("2440", 1250))))
    assert (status, code) == (409, "VAT_RC_BASIS_NOTHING_MISSING")
    assert "ingen fiktiv moms" in error["message"]
    door.correct.assert_not_awaited()

  async def test_adds_a_pair_per_momssats_that_falls_short_each_at_its_own_sats(self, door: Door) -> None:
    assert [gap["rcOutputAccount"] for gap in (await door.declared(TWO_RATES)).gaps] == ["2614", "2624"]
    res = await door.fix(TWO_RATES, EU_GOODS)
    assert res.json()["data"]["basis"] == [{"rate": 0.25, "account": "4515", "amount": 1000}, {"rate": 0.12, "account": "4516", "amount": 500}]
    after = await door.declared(door.corrected())
    assert after.gaps == []
    assert [after.rutor[ruta] for ruta in ("ruta20", "ruta30", "ruta31")] == [1500, 250, 60]

  async def test_classifies_each_momssats_on_its_own(self, door: Door) -> None:
    res = await door.fix(TWO_RATES, {**EU_SERVICE, "perOutputAccount": [{"rcOutputAccount": "2624", **EU_GOODS}]})
    assert res.json()["data"]["basis"] == [{"rate": 0.25, "account": "4535", "amount": 1000}, {"rate": 0.12, "account": "4516", "amount": 500}]
    after = await door.declared(door.corrected())
    assert (after.gaps, after.rutor["ruta20"], after.rutor["ruta21"]) == ([], 500, 1000)

  async def test_refuses_when_the_kontoplan_reads_the_basis_account_at_another_sats_than_the_fiktiv_moms(self, door: Door) -> None:
    await door.books.momskod("4536", "reverse_charge_eu_services", 0.25)
    original = (debit("6540", 500), *fiktiv_moms("2624", 60), credit("1930", 500))
    paired = await door.declared((*original, debit("4536", 500), credit("4598", 500)))
    assert [gap["rcOutputAccount"] for gap in paired.gaps] == ["2624"]
    status, code, error = answer(await door.fix(original))
    assert (status, code) == (409, "VAT_RC_BASIS_ACCOUNT_RATE_CONFLICT")
    assert error["message"].startswith("Konto 4536, där basbeloppet för 12 % ska bokföras")
    assert "välj 12 % under Standard moms på konto 4536 i kontoplanen" in error["message"]
    assert (error["details"]["account"], error["details"]["rate"]) == ("4536", 0.12)
    door.correct.assert_not_awaited()
    # With 4536 at 12 % the same click closes the gap.
    await door.books.session.execute(
      text("UPDATE chart_of_accounts SET default_vat_rate = 0.12 WHERE company_id = :c AND account_number = '4536'"), {"c": door.books.company_id}
    )
    assert (await door.fix(original)).status_code == 200
    assert (await door.declared(door.corrected())).gaps == []

  async def test_leaves_a_momssats_that_already_has_its_basis_alone(self, door: Door) -> None:
    res = await door.fix((debit("4515", 1000), credit("4598", 1000), *TWO_RATES), EU_GOODS)
    assert res.json()["data"]["basis"] == [{"rate": 0.12, "account": "4516", "amount": 500}]
    assert (await door.declared(door.corrected())).gaps == []

  async def test_refuses_when_the_verifikat_reports_its_basis_at_another_sats_than_its_fiktiv_moms(self, door: Door) -> None:
    await door.books.momskod("6550", "reverse_charge_eu_services", 0.12)
    status, code, error = answer(await door.fix((debit("6550", 1000), *fiktiv_moms("2614", 250), credit("1930", 1000))))
    assert (status, code) == (409, "VAT_RC_BASIS_RATE_MISMATCH")
    assert "annan momssats (12 %) än den fiktiva momsen (25 %)" in error["message"]
    assert "another VAT rate (12 %)" in error["message_en"]
    door.correct.assert_not_awaited()

  async def test_refuses_a_verifikat_on_an_account_whose_reverse_charge_momskod_has_no_momssats(self, door: Door) -> None:
    await door.books.momskod("4056", "reverse_charge_eu_goods", 0)
    original = (debit("4056", 1000), *fiktiv_moms("2614", 250), credit("1930", 1000))
    before = await door.declared(original)
    assert (before.rutor["ruta20"], len(before.gaps)) == (1000, 1)
    status, code, error = answer(await door.fix(original))
    assert (status, code, error["details"]["accounts"]) == (409, "VAT_RC_BASIS_ACCOUNT_WITHOUT_RATE", ["4056"])
    assert error["message"].startswith("Konto 4056 har en momskod för omvänd skattskyldighet")
    assert "under Standard moms på kontot i kontoplanen, eller ta bort momskoden" in error["message"]
    assert "chart of accounts" in error["message_en"]
    door.correct.assert_not_awaited()
    # What the kontoplan fixes.
    await door.books.session.execute(
      text("UPDATE chart_of_accounts SET default_vat_rate = 0.25 WHERE company_id = :c AND account_number = '4056'"), {"c": door.books.company_id}
    )
    assert (await door.declared(original)).gaps == []


class Run(NamedTuple):
  recorded: list[dict[str, Any]]
  events: list[dict[str, Any]]


SCENARIOS: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = [
  (
    scenario["name"],
    {**EU_SERVICE, "perOutputAccount": [{"rcOutputAccount": "2624", **EU_GOODS}]} if "per momssats" in scenario["name"] else EU_SERVICE,
    # The verifikat's own lines: the recorded call without the basis pairs.
    [line for line in scenario["corrections"][0][5] if "basbelopp" not in line.get("line_description", "").lower() and line["account_number"] != "4598"],
  )
  for scenario in FIXTURE
]


class TestEngineInput:
  """What the fix hands the storno service, compared with Accounted's committed fixture (fix.engine-input.json, copied verbatim)."""

  async def run(self, door: Door) -> list[Run]:
    runs = []
    for index, (name, body, lines) in enumerate(SCENARIOS):
      entry_id = await door.books.verifikat("2026-10-05")
      for order, line in enumerate(lines):
        await door.books.insert("journal_entry_lines", journal_entry_id=entry_id, sort_order=order, currency=None, **{"dimensions": {}, **line})
      spelled = {
        str(door.books.company_id): "00000000-0000-4000-8000-00000000c001",
        str(door.books.user_id): "00000000-0000-4000-8000-00000000a001",
        entry_id: f"00000000-0000-4000-8000-0000000e{index + 1:04d}",
      }
      door.correct.reset_mock()
      door.correct.return_value = {"reversal": {"id": f"storno-{spelled[entry_id]}"}, "corrected": {"id": f"correction-{spelled[entry_id]}"}}
      door.correct.side_effect = CorrectionChainTooDeepError(3, "A-1") if "refuses" in name else None
      res = await door.client.post(FIX, json={"entryId": entry_id, **body})
      corrections = []
      for call in door.correct.await_args_list:
        links = call.kwargs.get("business_events")
        options = [{"businessEvents": links}] if links else []
        corrections.append(record_engine_call([*(spelled.get(str(a), a) if i < 4 else a for i, a in enumerate(call.args)), *options]))
      answered = res.json()
      outcome = {"status": res.status_code, "body": answered.get("data") or {"error": answered["error"].get("code")}}
      events = await door.books.session.execute(
        text("SELECT * FROM business_events WHERE company_id = :c AND subject_id = :e ORDER BY kind DESC"),
        {"c": door.books.company_id, "e": entry_id},
      )
      runs.append(Run([{"name": name, "corrections": corrections, "outcome": outcome}], [dict(row) for row in events.mappings()]))
    return runs

  async def test_hands_the_storno_service_exactly_what_it_got_before_the_port(self, door: Door) -> None:
    runs = await self.run(door)
    assert [run.recorded[0] for run in runs] == FIXTURE
    assert [run.events for run in runs] == [[], [], []]

  async def test_with_posting_events_shadow_corrects_with_the_same_call_plus_only_the_two_links(self, door: Door, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    for run, off in zip(await self.run(door), FIXTURE, strict=True):
      (recorded,) = run.recorded
      assert recorded["outcome"] == off["outcome"]
      assert [without_event_links(call) for call in recorded["corrections"]] == off["corrections"]
      storno, correction = run.events
      assert [link for call in recorded["corrections"] for link in event_links_of(call)] == [
        {"id": str(storno["id"]), "role": "reversal", "onFailure": "log"},
        {"id": str(correction["id"]), "role": "correction", "onFailure": "log"},
      ]

  async def test_with_posting_events_shadow_a_refused_event_write_still_corrects_with_exactly_the_off_call(
    self, door: Door, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    async with refuse(door.books.session, "business_events", "INSERT", "business_events refused", "42501"):
      assert [run.recorded[0] for run in await self.run(door)] == FIXTURE

  async def test_with_posting_events_strict_a_refused_event_write_stops_the_door_before_the_storno_service(
    self, door: Door, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "strict")
    async with refuse(door.books.session, "business_events", "INSERT", "business_events refused", "42501"):
      for run in await self.run(door):
        assert run.recorded[0]["corrections"] == []
        assert run.recorded[0]["outcome"]["status"] >= 400

  async def test_records_the_storno_and_the_correction_the_correction_naming_the_basis_rule(self, door: Door, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    storno, correction = (await self.run(door))[0].events
    for event in (storno, correction):
      assert (event["subject_type"], event["category"], event["amount"], event["jurisdiction"]) == ("journal_entry", None, None, "SE")
      assert event["evidence"]["link_basis"] == "user_created"
    assert (storno["kind"], storno["mapping_version"]) == ("ledger.storno", None)
    assert correction["kind"] == "ledger.correction"
    assert correction["mapping_version"].startswith("se.vat-rc-basis-fix@")
