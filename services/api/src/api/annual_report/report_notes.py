"""What the K2 and the K3 notes share (src/lib/bokslut/arsredovisning/build-data.ts), so the two frameworks cannot disagree:
the aktiekapital, medelantal, skulder, säkerheter and koncern notes, and the register's figures for the roll-forward of
anläggningstillgångar with its tie to the books."""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report import company_facts_repository, repository
from api.annual_report.anlaggningstillgangar_note import AnlaggningAsset
from api.annual_report.asset_note_figures import AssetDepreciationFigures, PeriodLike, compute_asset_note_figures, has_component_rows, note_asset
from api.annual_report.in_year_opening import InYearOpeningOutcome, move_in_year_openings
from api.annual_report.register_disclosures import ManualDisclosureTexts, RegisterDisclosureTexts
from api.annual_report.trial_balance import TrialBalanceRow, amount, net
from api.annual_report.types import NoteEntry
from api.closing.asset_write_downs import write_down_movement
from api.common.format import intl_decimal
from api.companies.entity_type import is_entity_type, prepares_arsredovisning
from api.money import js_math_round, round_ore, to_double
from api.salary.medelantal import has_medelantal_override, resolve_medelantal_anstallda

_ZERO = Decimal(0)
_NOTHING = AssetDepreciationFigures(_ZERO, _ZERO, _ZERO)


@dataclass(frozen=True)
class NoteInputs:
  """What the notes of a year are built from."""

  company: company_facts_repository.CompanyFacts
  # The räkenskapsår the report is for, and every one the company has, oldest first.
  period: PeriodLike
  periods: Sequence[PeriodLike]
  # The year's narrative; empty when nothing is written.
  narrative: Mapping[str, Any]
  # The year's FULL trial balance: opening balances included, closing entries not excluded.
  tb_full_rows: Sequence[TrialBalanceRow]
  register_texts: RegisterDisclosureTexts | None
  # The asset register (closing.service.list_assets).
  assets: Sequence[Mapping[str, Any]]
  employees: Sequence[Mapping[str, Any]]


@dataclass
class Notes:
  """The notes in print order, and what the user must know about them."""

  entries: list[NoteEntry] = field(default_factory=list)
  warnings: list[str] = field(default_factory=list)
  # Faults that make the document wrong as filed: completeness blocks on them.
  errors: list[str] = field(default_factory=list)

  @property
  def next_number(self) -> int:
    return len(self.entries) + 1

  def add(self, title: str, body: str) -> None:
    self.entries.append({"number": self.next_number, "title": title, "body": body})

  def add_note(self, note: NoteEntry | None) -> None:
    if note:
      self.entries.append(note)


@dataclass(frozen=True)
class ShareCapital:
  """The registered share capital behind the Aktiekapital note (ÅRL 5 kap. 14 §)."""

  aktiekapital: Decimal
  antal_aktier: int


def share_capital_of(company: company_facts_repository.CompanyFacts) -> ShareCapital | None:
  """The company's share capital when both the amount and the number of shares are stored: a partial pair is missing (ÅRL 5
  kap. 34 § asks for the number of shares and the kvotvärde)."""
  if not company.aktiekapital or not company.antal_aktier:
    return None
  return ShareCapital(company.aktiekapital, company.antal_aktier)


def share_capital_text(share_capital: ShareCapital) -> str:
  """Kvotvärde is defined (ABL 1 kap 6 §) as aktiekapital / antal aktier; deriving it keeps the filed note consistent."""
  kvotvarde = round_ore(to_double(share_capital.aktiekapital) / share_capital.antal_aktier)
  return " ".join(
    [
      f"Aktiekapital: {intl_decimal(share_capital.aktiekapital, maximum_fraction_digits=0)} kr.",
      f"Antal aktier: {intl_decimal(share_capital.antal_aktier)}.",
      f"Kvotvärde per aktie: {intl_decimal(kvotvarde)} kr.",
    ]
  )


class MedelantalNote(NamedTuple):
  body: str
  warning: str | None


def resolve_medelantal_note(*, medelantal: int, has_override: bool, tb_full_rows: Iterable[TrialBalanceRow], subject: str = "Bolaget") -> MedelantalNote:
  """The body of the note on medelantal anställda, and a warning when the figure is missing rather than zero.

  The average is computed from the Löner employee records alone; a company whose salary is booked without them (by hand, an SIE
  import, a migrated year) computes 0. Posted activity on 7000-7399 in the year with no manual figure says the roster, not the
  payroll, is empty: the note then says the figure is missing. An explicit override (0 included) is the user's statement and
  wins. `subject`: "Bolaget" for an aktiebolag, "Föreningen" for an ekonomisk förening."""
  if medelantal > 0:
    return MedelantalNote(f"Under räkenskapsåret har medeltalet anställda uppgått till {medelantal}.", None)
  # Period activity, not the closing net: with the closing entry included every 7xxx account nets to zero after bokslut.
  salary_posted = any("7000" <= row["account_number"] <= "7399" and (amount(row, "period_debit") or amount(row, "period_credit")) for row in tb_full_rows)
  if salary_posted and not has_override:
    return MedelantalNote(
      "Uppgift om medelantal anställda saknas: ange antalet under Årsredovisning (not Medelantal anställda).",
      "Löner är bokförda på konto 7000-7399 men medelantal anställda kunde inte beräknas (inga anställda registrerade under Löner): ange antalet under "
      + "Årsredovisning (not Medelantal anställda).",
    )
  return MedelantalNote(f"{subject} har inte haft några anställda under räkenskapsåret.", None)


def add_medelantal_note(notes: Notes, inputs: NoteInputs) -> None:
  """Medelantal anställda (ÅRL 5:20 §): the FTE average, or the manual figure of the narrative. A form that prepares an
  årsredovisning discloses 0 too; any other only prints a figure."""
  entity_type = inputs.company.entity_type
  override = inputs.narrative.get("medelantal_anstallda_override")
  medelantal = resolve_medelantal_anstallda(override, inputs.employees, inputs.period.period_start, inputs.period.period_end)
  if medelantal <= 0 and not (is_entity_type(entity_type) and prepares_arsredovisning(entity_type)):
    return
  note = resolve_medelantal_note(
    subject="Föreningen" if entity_type == "ekonomisk_forening" else "Bolaget",
    medelantal=medelantal,
    has_override=has_medelantal_override(override),
    tb_full_rows=inputs.tb_full_rows,
  )
  notes.add("Medelantal anställda", note.body)
  if note.warning:
    notes.warnings.append(note.warning)


def add_long_term_debt_note(notes: Notes, narrative: Mapping[str, Any]) -> None:
  """Långfristiga skulder that fall due after more than five years (ÅRL 5:13 §). The amount is stated by hand: journal lines
  carry no loan maturity."""
  stated = narrative.get("long_term_debt_over_five_years")
  notes.add(
    "Långfristiga skulder",
    f"Av långfristiga skulder förfaller {intl_decimal(stated)} kr till betalning senare än fem år efter balansdagen."
    if stated and stated > 0
    else "Inga skulder förfaller till betalning senare än fem år efter balansdagen.",
  )


def add_parent_company_note(notes: Notes, disclosed: ManualDisclosureTexts) -> None:
  """Koncernförhållanden (BFNAR 2016:10 kap. 19, BFNAR 2012:1 kap. 8), when a parent company is stated or registered."""
  if not disclosed["parent_company_name"]:
    return
  parts = [f"Moderföretag: {disclosed['parent_company_name']}."]
  if disclosed["parent_company_org_number"]:
    parts.append(f"Organisationsnummer: {disclosed['parent_company_org_number']}.")
  if disclosed["parent_company_city"]:
    parts.append(f"Säte: {disclosed['parent_company_city']}.")
  notes.add("Koncernförhållanden", " ".join(parts))


class RollforwardAssets(NamedTuple):
  assets: list[AnlaggningAsset]
  # Per post, what moved from ingående to årets avskrivningar.
  in_year_openings: list[InYearOpeningOutcome]


async def build_rollforward_assets(
  session: AsyncSession, company_id: UUID, inputs: NoteInputs, post_of_account: Callable[[str], str | None]
) -> RollforwardAssets:
  """The register assets as the roll-forward note reads them, their depreciation from the posted schedules (the engine where
  none is posted) so the note ties to the ledger. An opening amount dated inside the year moves from ingående to årets
  avskrivningar where the post's books say it was booked in the year (in_year_opening.py)."""
  if not inputs.assets:
    return RollforwardAssets([], [])
  period = inputs.period
  schedules = await repository.posted_schedules(session, company_id)
  # Only an asset with components can have been split at the transition to K3.
  splits = await repository.transition_split_openings(session, company_id) if any(map(has_component_rows, inputs.assets)) else []
  computed = compute_asset_note_figures(
    assets=inputs.assets, posted_schedules=schedules, fiscal_periods=inputs.periods, current_period_id=period.id, transition_splits=splits
  )
  split_by_asset = {split.asset_id: split for split in splits}
  # A year before a K3 transition split reads the plain asset it was then.
  assets = [note_asset(asset, split_by_asset.get(asset["id"]), period.period_start) for asset in inputs.assets]
  figures, outcomes = move_in_year_openings(assets=assets, figures=computed, period=period, post_of_account=post_of_account, rows=inputs.tb_full_rows)

  def rollforward_asset(asset: Mapping[str, Any]) -> AnlaggningAsset:
    return {
      "category": asset["category"],
      "acquisition_date": asset["acquisition_date"],
      "acquisition_cost": asset["acquisition_cost"],
      "salvage_value": asset["salvage_value"],
      "useful_life_months": asset["useful_life_months"],
      "disposed_at": asset["disposed_at"],
      "acquisition_type": asset.get("acquisition_type") or "purchase",
      "bas_asset_account": asset["bas_asset_account"],
      "figures": figures.get(asset["id"], _NOTHING),
      # ÅRL 5 kap. 8 § p. 5: the year's nedskrivningar, from posted vouchers.
      "write_downs": write_down_movement(asset, period.period_start, period.period_end),
    }

  return RollforwardAssets([rollforward_asset(asset) for asset in assets], outcomes)


def _kr(value: Decimal) -> str:
  return intl_decimal(js_math_round(to_double(value)))


def check_rollforward_ties_out(notes: Notes, *, carrying: Decimal, tb_full_rows: Iterable[TrialBalanceRow], blocking: bool, impairments: Decimal) -> bool:
  """Check the note's closing redovisat värde against the balansräkning (1000-1299: immateriella and materiella
  anläggningstillgångar), the inconsistency ÅRL 5:8 § forbids in a filed document, and report one of more than 1 kr. Whether
  it ties.

  `blocking`: the register holds write-downs, so a mismatch reports nedskrivningar that are not on the books and the document
  may not be locked; else it is a warning (a register approximated before onboarding can differ by design). `impairments`:
  accumulated nedskrivningar booked outside the register, net debit, which the ledger note discloses (once)."""
  booked = sum((net(row, "closing") for row in tb_full_rows if "1000" <= row["account_number"] < "1300"), _ZERO)
  if abs(carrying + impairments - booked) <= 1:
    return True
  message = (
    f"Anläggningsnotens utgående redovisade värde ({_kr(carrying + impairments)} kr) stämmer inte med balansräkningens bokförda värde för konto "
    + f"1000-1299 ({_kr(booked)} kr). "
    + "Kontrollera att anläggningsregistret är komplett och att årets avskrivningar är bokförda."
  )
  if blocking:
    notes.errors.append(
      f"{message} Anläggningsregistret har nedskrivningar (ÅRL 4 kap. 5 §): noten måste stämma mot balansräkningen innan årsredovisningen kan låsas. "
      + "Kontrollera att nedskrivningarna och deras återföringar är bokförda på tillgångarnas konton."
    )
  else:
    notes.warnings.append(message)
  return False
