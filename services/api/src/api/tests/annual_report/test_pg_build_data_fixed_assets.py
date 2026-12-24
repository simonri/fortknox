"""src/lib/bokslut/arsredovisning/__tests__/arsredovisning-k3.test.ts, the note on anläggningstillgångar: write-downs (ÅRL 5 kap.
8 §), the rows the user states, opening amounts dated inside the year, and one source per nedskrivning."""

import re
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import pytest
from api.annual_report import repository
from api.tests.annual_report.report_company import ReportCompany, make_report_company, note, tb_row, ties_to_the_books, warnings_starting
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FRAMEWORKS = pytest.mark.parametrize("framework", ["k2", "k3"])
TWO_YEARS = {"2024": ("2024-01-01", "2024-12-31"), "2025": ("2025-01-01", "2025-12-31")}
IMPAIRMENT_ACCOUNT = "Ackumulerade nedskrivningar på byggnader och mark"
FOR_LAND = "^Anläggningsnoten för Byggnader och mark: "

type Row = dict[str, Any]


def ledger(account: str, opening: Any, debit: Any = 0, credit: Any = 0) -> Row:
  return tb_row(account, account, opening=opening, debit=debit, credit=credit)


def adjustment(adjustment_id: str, kind: str, day: str, amount: int, *, status: str = "posted") -> Row:
  return {
    "id": adjustment_id,
    "asset_id": "mark-1",
    "component_id": None,
    "kind": kind,
    "adjustment_date": day,
    "fiscal_period_id": "fp1",
    "amount": amount,
    "recoverable_amount": None,
    "reason": "Värdenedgång",
    "expense_account": "7720",
    "accumulated_account": "1118",
    "journal_entry_id": f"je-{adjustment_id}",
    "created_at": "2025-06-30T00:00:00Z",
    "journal_entry": {"status": status},
  }


def land(adjustments: Sequence[Row] = (), **overrides: Any) -> Row:
  return {
    "id": "mark-1",
    "name": "Tomt",
    "category": "land",
    "acquisition_date": "2020-01-01",
    "acquisition_cost": 900_000,
    "salvage_value": 0,
    "useful_life_months": 0,
    "depreciation_method": "linear",
    "bas_asset_account": "1130",
    "bas_accumulated_account": "1118",
    "bas_expense_account": "7820",
    "disposed_at": None,
    "k3_components": None,
    "components": [],
    "value_adjustments": list(adjustments),
    **overrides,
  }


# 100 000 written down through the register in 2024; in 2025 50 000 more and 20 000 reversed.
REGISTER = [
  adjustment("w1", "impairment", "2024-12-31", 100_000),
  adjustment("w2", "impairment", "2025-06-30", 50_000),
  adjustment("r1", "reversal", "2025-12-31", 20_000),
]
REGISTER_BEFORE_2025 = [adjustment("w0", "impairment", "2024-12-31", 130_000)]
MARK = land(REGISTER)
LATHE = land(
  id="machine-1",
  name="Svarv",
  category="machinery",
  acquisition_cost=400_000,
  useful_life_months=120,
  bas_asset_account="1210",
  bas_accumulated_account="1219",
  bas_expense_account="7831",
)


async def _company(
  session: AsyncSession, monkeypatch: pytest.MonkeyPatch, framework: str = "k2", *, stated: Row | None = None, stated_in_2024: Row | None = None
) -> ReportCompany:
  """`stated`, `stated_in_2024`: the rows of the note the user gave for the year, per balance sheet post."""
  company = await make_report_company(session, monkeypatch, framework, years=TWO_YEARS if stated_in_2024 else None)
  if stated:
    await company.write_narrative(fixed_asset_note_rows=stated)
  if stated_in_2024:
    await company.write_narrative("2024", fixed_asset_note_rows=stated_in_2024)
  return company


def _plant(company: ReportCompany, rows: Sequence[Row], assets: Sequence[Row] = (MARK,)) -> None:
  company.plant_rows(*rows)
  company.assets = list(assets)


def _plant_mark(company: ReportCompany, written_down_on_books: int) -> None:
  """The land on 1130 and its write-downs on 1118, which opened with the 100 000 of 2024 and was credited the 50 000 of 2025;
  the debit is what leaves `written_down_on_books` (the 20 000 reversal when the books agree)."""
  _plant(company, [ledger("1130", 900_000), ledger("1118", -100_000, 150_000 - written_down_on_books, 50_000)])


def _body(data: Any, title: str = "Anläggningstillgångar") -> str:
  """The note's body with plain spaces, empty without the note."""
  found = note(data, title)
  return re.sub(r"[^\S\n]", " ", found["body"]) if found else ""


def _matches(texts: Sequence[str], *patterns: str) -> bool:
  plain = [re.sub(r"\s", " ", text) for text in texts]
  return len(plain) == len(patterns) and all(re.search(pattern, text) for pattern, text in zip(patterns, plain, strict=True))


def _carrying(data: Any) -> list[tuple[str, Any]]:
  return [(table["post"], table["carrying"]) for table in note(data, "Anläggningstillgångar")["fixedAssets"]]


class TestWriteDowns:
  @FRAMEWORKS
  async def test_shows_the_years_write_down_and_reversal_and_ties_to_the_books(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, framework: str
  ) -> None:
    company = await _company(session, monkeypatch, framework)
    _plant_mark(company, 130_000)
    data = await company.build()
    body = _body(data)
    # K2 prints the note per balance sheet post with the taxonomy's row names; K3 per register category.
    k2 = framework == "k2"
    for line in (
      "Byggnader och mark" if k2 else "Mark",
      "Ingående nedskrivningar: −100 000 kr" if k2 else "Ingående ackumulerade nedskrivningar: −100 000 kr",
      "Årets nedskrivningar: −50 000 kr",
      "Återförda nedskrivningar: 20 000 kr" if k2 else "Årets återförda nedskrivningar: 20 000 kr",
      "Utgående nedskrivningar: −130 000 kr" if k2 else "Utgående ackumulerade nedskrivningar: −130 000 kr",
      "Redovisat värde: 770 000 kr" if k2 else "Utgående redovisat värde: 770 000 kr",
    ):
      assert line in body
    assert ties_to_the_books(data)

  @FRAMEWORKS
  async def test_blocks_a_note_that_does_not_tie_while_the_register_holds_write_downs(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, framework: str
  ) -> None:
    company = await _company(session, monkeypatch, framework)
    # The reversal never reached 1118: the books say 150 000.
    _plant_mark(company, 150_000)
    data = await company.build()
    assert _matches(data["errors"], r"^Anläggningsnotens .*innan årsredovisningen kan låsas")
    assert not warnings_starting(data, "Anläggningsnoten")


class TestTheRowsTheUserStates:
  """K2: rows neither the register nor the ledger can tell apart. They print in the note and must leave it tied to the books."""

  TRANSLATED = {"ByggnaderMark": {"cost.omrakningsdifferenser": 200_000}}

  async def test_print_and_carry_the_tables_for_the_ixbrl_tags(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await _company(session, monkeypatch, stated=self.TRANSLATED)
    _plant(company, [ledger("1130", 900_000, 200_000), ledger("1118", -100_000, 20_000, 50_000)])
    data = await company.build()
    for line in (
      "Ingående anskaffningsvärden: 900 000 kr",
      "Omräkningsdifferenser: 200 000 kr",
      "Utgående anskaffningsvärden: 1 100 000 kr",
      "Redovisat värde: 970 000 kr",
    ):
      assert line in _body(data)
    assert _carrying(data) == [("ByggnaderMark", 970_000)]
    assert ties_to_the_books(data)

  async def test_block_when_they_leave_the_note_untied(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await _company(session, monkeypatch, stated=self.TRANSLATED)
    # Stated but never booked: 1130 still holds 900 000.
    _plant_mark(company, 130_000)
    data = await company.build()
    assert _matches(
      data["errors"],
      FOR_LAND
      + r"redovisat värde \(970 000 kr\) .*\(770 000 kr\)\. Noten har rader som angetts för året eller tidigare år"
      + ".*innan årsredovisningen kan låsas",
    )
    assert not warnings_starting(data, "Anläggningsnoten")

  async def test_open_the_next_year_without_anyone_restating_them(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await _company(session, monkeypatch, stated_in_2024=self.TRANSLATED)
    _plant(company, [ledger("1130", 1_100_000), ledger("1118", -100_000, 20_000, 50_000)])
    data = await company.build()
    assert "Ingående anskaffningsvärden: 1 100 000 kr" in _body(data)
    assert "Omräkningsdifferenser" not in _body(data)
    assert "Utgående anskaffningsvärden: 1 100 000 kr" in _body(data)
    assert _carrying(data) == [("ByggnaderMark", 970_000)]
    assert ties_to_the_books(data)

  async def test_the_years_own_rows_do_not_open_the_year_too(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await make_report_company(session, monkeypatch, years=TWO_YEARS)
    await company.write_narrative(fixed_asset_note_rows=self.TRANSLATED)
    _plant(company, [ledger("1130", 900_000, 200_000), ledger("1118", -100_000, 20_000, 50_000)])
    data = await company.build()
    assert "Ingående anskaffningsvärden: 900 000 kr" in _body(data)
    assert "Omräkningsdifferenser: 200 000 kr" in _body(data)
    assert _carrying(data) == [("ByggnaderMark", 970_000)]
    assert "errors" not in data

  async def test_block_a_later_year_whose_books_do_not_hold_them(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await _company(session, monkeypatch, stated_in_2024=self.TRANSLATED)
    _plant_mark(company, 130_000)
    assert _matches(
      (await company.build())["errors"],
      FOR_LAND + r"redovisat värde \(970 000 kr\) .*\(770 000 kr\)\. Noten har rader som angetts för året eller tidigare år",
    )

  async def test_block_an_opening_balance_the_books_did_not_hold(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await _company(session, monkeypatch, stated={"ByggnaderMark": {"cost.omrakningsdifferenser": 10_000}})
    _plant(company, [ledger("1130", 0, 910_000)], [land()])
    assert _matches(
      (await company.build())["errors"],
      FOR_LAND
      + r"ingående redovisat värde \(900 000 kr\) .*\(0 kr\)\. Noten har rader som angetts för året eller tidigare år"
      + ".*innan årsredovisningen kan låsas",
    )

  async def test_block_an_omrakningsdifferens_in_each_block_that_cancel_and_are_not_booked(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # 20 000 more anskaffningsvärde and 20 000 more avskrivningar leave the post's value where it was.
    company = await _company(
      session, monkeypatch, stated={"ByggnaderMark": {"cost.omrakningsdifferenser": 20_000, "depreciation.omrakningsdifferenser": -20_000}}
    )
    # Nothing moved on the post's accounts: its value ties, the rows are in no account.
    _plant(company, [ledger("1130", 900_000)], [land()])
    assert _matches(
      (await company.build())["errors"],
      FOR_LAND + "omräkningsdifferensen i anskaffningsvärdena är angiven till 20 000 kr, men postens anskaffningskonton har under året ändrats med 0 kr",
      FOR_LAND + "omräkningsdifferensen i avskrivningarna är angiven till −20 000 kr",
    )
    # Booked on the anskaffningskonto and on an account of accumulated avskrivningar, the same rows stand.
    _plant(company, [ledger("1130", 900_000, 20_000), tb_row("1119", "Ackumulerade avskrivningar på byggnader", credit=20_000)], [land()])
    booked = await company.build()
    assert ties_to_the_books(booked)
    for line in ("Utgående anskaffningsvärden: 920 000 kr", "Utgående avskrivningar: −20 000 kr", "Redovisat värde: 900 000 kr"):
      assert line in _body(booked)

  async def test_tie_each_post_to_its_own_not_only_the_note(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    # Two posts with opposite signs, never booked: the note's total still ties, each post is 70 000 off.
    company = await _company(
      session,
      monkeypatch,
      stated={
        "ByggnaderMark": {"cost.omrakningsdifferenser": 70_000},
        "MaskinerAndraTekniskaAnlaggningar": {"cost.omrakningsdifferenser": -70_000},
      },
    )
    _plant_mark(company, 130_000)
    assert _matches(
      (await company.build())["errors"],
      FOR_LAND + r"redovisat värde \(840 000 kr\) .*\(770 000 kr\)",
      r"^Anläggningsnoten för Maskiner och andra tekniska anläggningar: redovisat värde \(-70 000 kr\) .*\(0 kr\)",
    )

  async def test_are_ignored_under_k3(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await _company(session, monkeypatch, "k3", stated=self.TRANSLATED)
    _plant_mark(company, 130_000)
    data = await company.build()
    assert "Omräkningsdifferenser" not in _body(data)
    assert "fixedAssets" not in note(data, "Anläggningstillgångar")

  async def test_the_build_fails_when_the_narrative_cannot_be_read(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    # Its stated rows would be missing from a note that still ties.
    company = await _company(session, monkeypatch)
    _plant_mark(company, 130_000)

    async def unreadable(*_args: Any) -> None:
      raise ConnectionError("connection reset")

    monkeypatch.setattr(repository, "narrative", unreadable)
    with pytest.raises(ConnectionError, match="connection reset"):
      await company.build()


class TestTheRegisterAgainstTheBooks:
  """K2: every post is tied to the books, at its opening too."""

  @pytest.fixture
  def planted(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Any:
    async def build(rows: Sequence[Row], assets: Sequence[Row] = (land(),)) -> Any:
      company = await _company(session, monkeypatch)
      _plant(company, rows, assets)
      return await company.build()

    return build

  async def test_reports_an_opening_balance_the_books_did_not_hold_when_the_note_closes_right(self, planted: Any) -> None:
    # Bought and booked in 2025 but registered as acquired in 2020: the note opens with 900 000 and shows no inköp.
    data = await planted([ledger("1130", 0, 900_000)])
    assert "errors" not in data
    assert _matches(
      warnings_starting(data, "Anläggningsnoten"),
      FOR_LAND + r"ingående redovisat värde \(900 000 kr\) stämmer inte med postens bokförda värde vid årets ingång \(0 kr\)\..*anskaffningsdatum",
    )

  async def test_names_a_post_the_register_alone_fills_only_when_the_note_as_a_whole_ties(self, planted: Any) -> None:
    # 100 000 of the land is booked on a machine account.
    data = await planted([ledger("1130", 800_000), ledger("1210", 100_000)])
    assert "errors" not in data
    assert _matches(
      warnings_starting(data, "Anläggningsnoten"),
      FOR_LAND + r"redovisat värde \(900 000 kr\) .*\(800 000 kr\)\. Kontrollera att tillgångarna",
    )

  async def test_reports_the_note_as_a_whole_not_each_post_when_it_does_not_tie(self, planted: Any) -> None:
    data = await planted([ledger("1130", 800_000)])
    assert _matches(warnings_starting(data, "Anläggningsnoten"), "^Anläggningsnotens utgående redovisade värde")

  async def test_reports_an_opening_balance_the_books_did_not_hold_beside_a_note_that_is_off_as_a_whole(self, planted: Any) -> None:
    # The land is registered too early and the machine's account holds 10 000 less than the register: two causes.
    data = await planted([ledger("1130", 0, 900_000), ledger("1210", 390_000)], [land(), LATHE])
    assert "errors" not in data
    assert _matches(
      warnings_starting(data, "Anläggningsnoten"),
      "^Anläggningsnotens utgående redovisade värde",
      FOR_LAND + r"ingående redovisat värde \(900 000 kr\)",
    )

  @pytest.mark.parametrize(
    ("booked", "registered", "printed"),
    [
      # The books hold 60 öre more than the register: within the krona the tie allows.
      (Decimal("900000.6"), Decimal("900000"), 900_001),
      (Decimal("900001.6"), Decimal("900000.61"), 900_002),
    ],
  )
  async def test_prints_the_balance_sheet_post_as_the_redovisat_varde_of_a_note_that_ties(
    self, planted: Any, booked: Decimal, registered: Decimal, printed: int
  ) -> None:
    data = await planted([ledger("1130", booked)], [land(acquisition_cost=registered)])
    assert _carrying(data)[0][1] == printed
    assert f"Redovisat värde: 900 00{printed % 10} kr" in _body(data)
    assert not warnings_starting(data, "Anläggningsnoten")


class TestTheAvskrivningarNote:
  async def test_carries_its_rows_per_balance_sheet_post_for_the_tagged_table(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await _company(session, monkeypatch)
    _plant(company, [ledger("1130", 900_000), ledger("1210", 400_000)], [land(), LATHE])
    entry = note(await company.build(), "Avskrivningar")
    assert entry["body"].split("\n") == ["Avskrivningar görs linjärt över bedömd nyttjandeperiod:", "• Maskiner: 10 år", "Mark skrivs inte av."]
    assert entry["depreciationPrinciples"] == [{"label": "Maskiner", "period": "10 år", "post": "MaskinerAndraTekniskaAnlaggningar"}]

  async def test_reads_the_register_as_it_stood_on_the_balance_sheet_date(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    def depreciable(**overrides: Any) -> Row:
      return land(
        **{
          "category": "equipment",
          "acquisition_cost": 60_000,
          "useful_life_months": 60,
          "bas_asset_account": "1220",
          "bas_accumulated_account": "1229",
          "bas_expense_account": "7832",
          **overrides,
        }
      )

    company = await _company(session, monkeypatch)
    _plant(
      company,
      [ledger("1130", 900_000), ledger("1220", 60_000)],
      [
        land(),
        # On the books at the balance sheet date.
        depreciable(id="sold-later", name="Dator", disposed_at="2026-01-15"),
        depreciable(
          id="bought-later",
          name="Svarv",
          category="machinery",
          useful_life_months=120,
          bas_asset_account="1210",
          bas_accumulated_account="1219",
          acquisition_date="2026-02-01",
        ),
        depreciable(
          id="sold-in-year",
          name="Bil",
          category="vehicle",
          useful_life_months=96,
          bas_asset_account="1240",
          bas_accumulated_account="1249",
          disposed_at="2025-11-30",
        ),
      ],
    )
    entry = note(await company.build(), "Avskrivningar")
    assert entry["depreciationPrinciples"] == [{"label": "Inventarier", "period": "5 år", "post": "InventarierVerktygInstallationer"}]
    assert "Maskiner" not in entry["body"]

  async def test_a_company_with_mark_only_has_the_sentence_and_no_rows(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await _company(session, monkeypatch)
    _plant(company, [ledger("1130", 900_000)], [land()])
    entry = note(await company.build(), "Avskrivningar")
    assert entry["body"] == "Mark skrivs inte av."
    assert "depreciationPrinciples" not in entry


class TestAnOpeningAmountDatedInsideTheYear:
  """in-year-opening.ts: the part the books took in during the year is årets avskrivningar (ÅRL 5 kap. 8 § första stycket 4),
  and the note opens with what the books closed the year before with (2 kap. 4 § första stycket 7)."""

  # 60 000 kr over 60 months from 2023-01-01, taken over with 30 000 kr depreciated per 2025-06-30: the books opened 2025 with
  # 24 000 on 1229 and the previous system booked 6 000 more before July.
  MACHINE = land(
    id="a1",
    name="Maskin",
    category="equipment",
    acquisition_date="2023-01-01",
    acquisition_cost=60_000,
    useful_life_months=60,
    bas_asset_account="1220",
    bas_accumulated_account="1229",
    bas_expense_account="7832",
    opening_accumulated_depreciation=30_000,
    opening_depreciation_date="2025-06-30",
  )
  OPENING = {"k2": "Ingående avskrivningar", "k3": "Ingående ackumulerade avskrivningar"}
  FOR_INVENTARIER = "^Anläggningsnoten för Inventarier, verktyg och installationer: "

  async def _build(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, framework: str, *rows: Row) -> Any:
    company = await _company(session, monkeypatch, framework)
    _plant(company, rows, [self.MACHINE])
    return await company.build()

  @FRAMEWORKS
  async def test_opens_at_the_books_and_shows_the_whole_years_avskrivningar(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, framework: str
  ) -> None:
    # The previous system's 6 000 and the plan's 6 049 from July.
    data = await self._build(session, monkeypatch, framework, ledger("1220", 60_000), ledger("1229", -24_000, 0, 12_049))
    assert f"{self.OPENING[framework]}: −24 000 kr" in _body(data)
    assert "Årets avskrivningar: −12 049 kr" in _body(data)
    assert warnings_starting(data, "Anläggningsnot") == []

  @FRAMEWORKS
  async def test_keeps_the_registers_figures_with_a_warning_when_the_years_end_does_not_agree(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, framework: str
  ) -> None:
    # 1229 holds only the first half.
    data = await self._build(session, monkeypatch, framework, ledger("1220", 60_000), ledger("1229", -24_000, 0, 6_000))
    assert f"{self.OPENING[framework]}: −30 000 kr" in _body(data)
    assert "Årets avskrivningar: −6 049 kr" in _body(data)
    warnings = warnings_starting(data, "Anläggningsnot")
    assert any(warning.startswith("Anläggningsnotens utgående redovisade värde") for warning in warnings)
    # K3 ties only the note's total: the post is named on its own.
    if framework == "k3":
      named = self.FOR_INVENTARIER + r"ackumulerade avskrivningar vid årets ingång \(30 000 kr\) stämmer inte med postens bokförda \(24 000 kr\)"
      assert any(_matches([warning], named) for warning in warnings)
    else:
      assert len(warnings) == 1

  @FRAMEWORKS
  async def test_warns_when_the_posts_anskaffningsvarden_differ_from_the_books_while_the_move_is_made(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, framework: str
  ) -> None:
    # The books also held a machine of 10 000 with 4 000 depreciated that the register lacks, sold in the year.
    data = await self._build(session, monkeypatch, framework, ledger("1220", 70_000, 0, 10_000), ledger("1229", -28_000, 4_000, 12_049))
    assert f"{self.OPENING[framework]}: −28 000 kr" in _body(data)
    assert _matches(
      warnings_starting(data, "Anläggningsnot"),
      self.FOR_INVENTARIER
      + (
        r"ingående anskaffningsvärden \(60 000 kr\) stämmer inte med postens bokförda \(70 000 kr\)"
        if framework == "k3"
        else r"ingående redovisat värde \(32 000 kr\) stämmer inte med postens bokförda värde vid årets ingång \(42 000 kr\)"
      ),
    )


class TestOneSourcePerNedskrivning:
  """Posted through the register, a nedskrivning is in the roll-forward; what the ledger's write-down accounts hold beyond that
  (booked by hand, or before Fortknox) is in the ledger note under K3 and in the post's table under K2. Never both."""

  LEDGER_NOTE = "Nedskrivningar av anläggningstillgångar"
  OUTSIDE = "Nedskrivningar utanför anläggningsregistret"

  @staticmethod
  def _plant(company: ReportCompany, adjustments: Sequence[Row], *, opening: int, written: int, released: int) -> None:
    _plant(
      company,
      [tb_row("1130", "Mark", opening=900_000), tb_row("1118", IMPAIRMENT_ACCOUNT, opening=-opening, debit=released, credit=written)],
      [land(adjustments)],
    )

  @FRAMEWORKS
  async def test_posted_through_the_register_is_shown_once_in_the_roll_forward(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, framework: str
  ) -> None:
    company = await _company(session, monkeypatch, framework)
    self._plant(company, REGISTER, opening=100_000, written=50_000, released=20_000)
    data = await company.build()
    assert "Årets nedskrivningar: −50 000 kr" in _body(data)
    assert ("Redovisat värde: 770 000 kr" if framework == "k2" else "Utgående redovisat värde: 770 000 kr") in _body(data)
    assert note(data, self.LEDGER_NOTE) is None
    assert ties_to_the_books(data)

  @FRAMEWORKS
  async def test_booked_by_hand_is_shown_once_from_the_ledger(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, framework: str) -> None:
    company = await _company(session, monkeypatch, framework)
    self._plant(company, [], opening=0, written=40_000, released=0)
    data = await company.build()
    rollforward, ledger_note = _body(data), _body(data, self.LEDGER_NOTE)
    if framework == "k2":
      assert "Årets nedskrivningar: −40 000 kr" in rollforward
      assert "Redovisat värde: 860 000 kr" in rollforward
      assert not ledger_note
    else:
      assert "nedskrivningar" not in rollforward
      assert IMPAIRMENT_ACCOUNT in ledger_note
      assert "Årets nedskrivningar: −40 000 kr" in ledger_note
      assert "utanför anläggningsregistret" not in ledger_note
    assert ties_to_the_books(data)

  @FRAMEWORKS
  async def test_with_both_what_the_register_did_not_book_is_shown_once_beside_it(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, framework: str
  ) -> None:
    company = await _company(session, monkeypatch, framework)
    # 30 000 more booked by hand on 1118 in 2025, beside the register's.
    self._plant(company, REGISTER, opening=100_000, written=80_000, released=20_000)
    data = await company.build()
    rollforward, ledger_note = _body(data), _body(data, self.LEDGER_NOTE)
    if framework == "k2":
      assert "Årets nedskrivningar: −80 000 kr" in rollforward
      assert "Utgående nedskrivningar: −160 000 kr" in rollforward
      assert not ledger_note
    else:
      assert "Årets nedskrivningar: −50 000 kr" in rollforward
      assert "Utgående ackumulerade nedskrivningar: −130 000 kr" in rollforward
      for line in ("utanför anläggningsregistret", "Ingående nedskrivningar: 0 kr", "Årets nedskrivningar: −30 000 kr", "Utgående nedskrivningar: −30 000 kr"):
        assert line in ledger_note
    assert ties_to_the_books(data)

  @pytest.mark.parametrize(
    ("written", "stated", "adjustments", "opening", "released", "lines"),
    [
      # The register's 50 000 and 11 000 from the fusion were booked on 1118 in 2025.
      pytest.param(
        61_000,
        {"impairment.fusion": 11_000},
        REGISTER,
        100_000,
        20_000,
        ["Fusion: −11 000 kr", "Utgående nedskrivningar: −141 000 kr", "Redovisat värde: 759 000 kr"],
        id="taken over in a fusion, once, on its stated row",
      ),
      pytest.param(
        91_000,
        {"impairment.fusion": 11_000},
        REGISTER,
        100_000,
        20_000,
        ["Fusion: −11 000 kr", "Årets nedskrivningar: −80 000 kr", "Utgående nedskrivningar: −171 000 kr"],
        id="booked by hand, in the same table as the stated row",
      ),
      # Last year's fusion nedskrivning is on 1118 beyond the register's 130 000.
      pytest.param(
        0,
        None,
        REGISTER_BEFORE_2025,
        141_000,
        0,
        ["Ingående nedskrivningar: −141 000 kr", "Utgående nedskrivningar: −141 000 kr"],
        id="the year after, the note opens with what the stated row closed with",
      ),
      # 11 000 booked by hand before the year; debited in the year by the omklassificering.
      pytest.param(
        0,
        {"impairment.omklassificeringar": 11_000},
        [],
        11_000,
        11_000,
        ["Ingående nedskrivningar: −11 000 kr", "Omklassificeringar: 11 000 kr", "Utgående nedskrivningar: 0 kr", "Redovisat värde: 900 000 kr"],
        id="moved out of the post and stated, the post is at what its accounts hold",
      ),
    ],
  )
  async def test_k2_beside_stated_rows(
    self,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    written: int,
    stated: Row | None,
    adjustments: list[Row],
    opening: int,
    released: int,
    lines: list[str],
  ) -> None:
    company = await _company(session, monkeypatch, stated={"ByggnaderMark": stated} if stated else None)
    self._plant(company, adjustments, opening=opening, written=written, released=released)
    data = await company.build()
    for line in lines:
      assert line in _body(data)
    assert note(data, self.LEDGER_NOTE) is None
    assert ties_to_the_books(data)

  @pytest.mark.parametrize(
    ("stated", "adjustments", "movements", "errors"),
    [
      pytest.param(
        {"impairment.omklassificeringar": 11_000},
        [],
        (0, 0, 0),
        [
          FOR_LAND + "de angivna raderna minskar nedskrivningarna med 11 000 kr, men postens nedskrivningskonton har debiterats 0 kr",
          FOR_LAND + r"redovisat värde \(911 000 kr\) .*\(900 000 kr\)",
        ],
        id="a decrease the accounts never held",
      ),
      pytest.param(
        {"impairment.fusion": 11_000},
        REGISTER,
        (100_000, 50_000, 20_000),
        [
          FOR_LAND + "de angivna raderna ökar nedskrivningarna med 11 000 kr, men postens nedskrivningskonton har krediterats 0 kr",
          FOR_LAND + ".*innan årsredovisningen kan låsas",
        ],
        id="a nedskrivning that is not on the books",
      ),
    ],
  )
  async def test_k2_stated_rows_the_books_do_not_hold_block(
    self,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    stated: Row,
    adjustments: list[Row],
    movements: tuple[int, int, int],
    errors: list[str],
  ) -> None:
    company = await _company(session, monkeypatch, stated={"ByggnaderMark": stated})
    opening, written, released = movements
    self._plant(company, adjustments, opening=opening, written=written, released=released)
    assert _matches((await company.build())["errors"], *errors)

  async def test_k2_stated_rows_that_cancel_block_when_the_accounts_support_neither(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    # 50 000 from before; the year credited 10 000 and debited nothing. A fusion of 20 000 and a försäljning of 10 000 close at
    # the same 60 000.
    company = await _company(session, monkeypatch, stated={"ByggnaderMark": {"impairment.fusion": 20_000, "impairment.forsaljningar": 10_000}})
    self._plant(company, [], opening=50_000, written=10_000, released=0)
    data = await company.build()
    assert "Utgående nedskrivningar: −60 000 kr" in _body(data)
    assert _matches(
      data["errors"],
      "ökar nedskrivningarna med 20 000 kr, men postens nedskrivningskonton har krediterats 10 000 kr",
      "minskar nedskrivningarna med 10 000 kr, men postens nedskrivningskonton har debiterats 0 kr",
    )

  async def test_k2_says_when_the_accounts_released_an_amount_beyond_the_register(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    # 30 000 booked by hand before the year, 12 000 of it debited in 2025: it prints as an återföring.
    company = await _company(session, monkeypatch)
    self._plant(company, [], opening=30_000, written=0, released=12_000)
    data = await company.build()
    assert "Återförda nedskrivningar: 12 000 kr" in _body(data)
    assert ties_to_the_books(data)
    assert _matches(
      warnings_starting(data, self.OUTSIDE),
      "Byggnader och mark: postens nedskrivningskonton har debiterats 12 000 kr under året utöver registret",
    )
    # Stated as having left with a sold asset, nothing is left to say.
    await company.write_narrative(fixed_asset_note_rows={"ByggnaderMark": {"impairment.forsaljningar": 12_000}})
    stated = await company.build()
    assert "Försäljningar/utrangeringar: 12 000 kr" in _body(stated)
    assert "Återförda nedskrivningar" not in _body(stated)
    assert warnings_starting(stated, self.OUTSIDE) == []
    assert ties_to_the_books(stated)

  async def test_k2_posted_through_the_register_and_reversed_by_storno_is_none(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await _company(session, monkeypatch)
    # The register's adjustment is gone with its verifikat; the ledger holds the credit and the debit of the storno.
    self._plant(company, [adjustment("w9", "impairment", "2025-06-30", 40_000, status="reversed")], opening=0, written=40_000, released=40_000)
    original = await company.post(1, "2025-06-30", ("7720", 40_000, 0), ("1118", 0, 40_000), source_type="system")
    await company.reverse(2, "2025-06-30", original, ("1118", 40_000, 0), ("7720", 0, 40_000))
    data = await company.build()
    assert "nedskrivningar" not in _body(data).lower()
    assert "Redovisat värde: 900 000 kr" in _body(data)
    assert note(data, self.LEDGER_NOTE) is None
    assert warnings_starting(data, self.OUTSIDE) == []
    assert ties_to_the_books(data)

  @pytest.mark.parametrize("emptied_account", [[tb_row("1118", IMPAIRMENT_ACCOUNT)], []], ids=["still in the trial balance", "gone from it"])
  async def test_k2_a_register_write_down_held_on_another_account_of_the_post_is_shown_once(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, emptied_account: list[Row]
  ) -> None:
    # Written down through the register on 1118 in 2024 and moved by hand to 1158 before 2025.
    company = await _company(session, monkeypatch)
    moved = [tb_row("1130", "Mark", opening=900_000), tb_row("1158", "Ackumulerade nedskrivningar på markanläggningar", opening=-130_000)]
    _plant(company, [*moved, *emptied_account], [land(REGISTER_BEFORE_2025)])
    data = await company.build()
    for line in ("Ingående nedskrivningar: −130 000 kr", "Utgående nedskrivningar: −130 000 kr", "Redovisat värde: 770 000 kr"):
      assert line in _body(data)
    assert note(data, self.LEDGER_NOTE) is None
    assert ties_to_the_books(data)

  async def test_k2_a_movement_between_two_write_down_accounts_and_a_verifikat_with_its_storno_are_none(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # 30 000 written down by hand before 2025. In 2025 10 000 of it was moved from 1118 to 1158, and a write-down of 5 000 was
    # booked on 1118 and reversed again by storno.
    company = await _company(session, monkeypatch)
    _plant(
      company,
      [
        tb_row("1130", "Mark", opening=900_000),
        tb_row("1118", IMPAIRMENT_ACCOUNT, opening=-30_000, debit=15_000, credit=5_000),
        tb_row("1158", "Ackumulerade nedskrivningar på markanläggningar", credit=10_000),
      ],
      [land()],
    )
    await company.post(1, "2025-03-01", ("1118", 10_000, 0), ("1158", 0, 10_000))
    write_down = await company.post(2, "2025-05-01", ("7720", 5_000, 0), ("1118", 0, 5_000))
    await company.reverse(3, "2025-05-02", write_down, ("1118", 5_000, 0), ("7720", 0, 5_000))
    data = await company.build()
    body = _body(data)
    for line in ("Ingående nedskrivningar: −30 000 kr", "Utgående nedskrivningar: −30 000 kr", "Redovisat värde: 870 000 kr"):
      assert line in body
    assert "Årets nedskrivningar" not in body
    assert "Återförda nedskrivningar" not in body
    assert ties_to_the_books(data)
    # The ledger note has nothing left to say about the post.
    assert note(data, self.LEDGER_NOTE) is None
