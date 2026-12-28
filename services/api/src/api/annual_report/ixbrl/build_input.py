"""The iXBRL input of a fiscal period (src/lib/bokslut/ixbrl/build-input.ts).

Reuses the PDF builder's report: its narrative texts, noter and flerårsöversikt, and the K2 mapping of BOTH years to risbs concepts
(jämförelsesiffror: kontrollera 3006/3007) it was built from, so the two documents read one set of trial balances. Adds what iXBRL needs
on top: per-signer dates from the signature flow and the fastställelseintyg's undertecknare."""

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report import repository
from api.annual_report.build_data import ArsredovisningBuild, ComparisonYear, build_arsredovisning_report
from api.annual_report.datering import arsredovisning_datering
from api.annual_report.disposition_text import disposition_text
from api.annual_report.equity_specification import k2_equity_table_input
from api.annual_report.ixbrl.document.xml import plain, whole
from api.annual_report.ixbrl.entry_points import resolve_entry_point
from api.annual_report.ixbrl.input_warnings import AGM_DATE_MISSING_WARNING, AGM_DECISION_MISSING_WARNING, NO_SIGNERS_WARNING, NOT_ALL_SIGNED_WARNING
from api.annual_report.ixbrl.k2_mapper import K2MappingResult
from api.annual_report.ixbrl.k3_adapters import k3_balance_sheet_source, k3_cash_flow_input, k3_equity_input, k3_forvaltningsberattelse_items
from api.annual_report.ixbrl.k3_release import k3_ixbrl_enabled
from api.annual_report.ixbrl.revisorspateckning import build_revisorspateckning, split_name, split_roster
from api.annual_report.ixbrl.types import (
  FlerarsRow,
  IxbrlArsredovisningInput,
  IxbrlDisclosures,
  IxbrlFaststallelseintyg,
  IxbrlMedelantal,
  IxbrlNote,
  IxbrlPeriod,
  IxbrlSigner,
  Resultatdisposition,
)
from api.annual_report.ixbrl.whole_kronor import round_whole
from api.annual_report.narrative_service import get_medelantal_override
from api.annual_report.profile_service import get_annual_report_profile
from api.annual_report.register_disclosures import effective_disclosure_texts
from api.annual_report.signature_pages import signature_date
from api.annual_report.signature_service import list_signature_requests
from api.annual_report.types import ArsredovisningData, NoteEntry
from api.bookkeeping.validate_period_duration import is_first_fiscal_period
from api.common.dates import today_iso_stockholm
from api.common.js_json import js_to_number
from api.common.js_regex import js_re
from api.corporate.disposition_sentence import stated_dividend
from api.salary.medelantal import resolve_medelantal_anstallda

if TYPE_CHECKING:
  from api.annual_report.model import CertificateSigner

# TA §4.3.4-4.3.5: "<leverantör> - <produkt>", version "<huvud>.<revision>". The leverantör is the legal entity behind the product (the
# party that signs Bolagsverket's agreement); the version is the generator's, registered with Bolagsverket, which can refuse filings from
# a version it no longer supports (felkod 4002), so bump it together with them, not per deploy.
PROGRAMVARA_NAMN = "Arcim Technology AB - Fortknox"
PROGRAMVARA_VERSION = "1.0"

_VD_ROLE = re.compile(r"verkställande direktör|^vd$", re.IGNORECASE)
_MEDELANTAL_TITLE = js_re("medelantal.*anst", "i")
_MEDELANTAL_FIGURE = js_re(r"uppgått till\s+([\d,.]+)", "i")
_ZERO = Decimal(0)


async def build_ixbrl_input(
  session: AsyncSession,
  company_id: UUID,
  fiscal_period_id: UUID,
  *,
  undertecknare: "CertificateSigner | None" = None,
  proposed_dividend: Decimal | None = None,
  today_iso: str | None = None,
  report: ArsredovisningBuild | None = None,
  signature_requests: Sequence[Mapping[str, Any]] | None = None,
  profile: Mapping[str, Any] | None = None,
) -> IxbrlArsredovisningInput:
  """`undertecknare` signs the fastställelseintyg (the first board member when None); `proposed_dividend` replaces the report's.
  `report`, `signature_requests` and `profile` reuse what a canonical model already read, so PDF and iXBRL cannot diverge."""
  built = report or await build_arsredovisning_report(session, company_id, fiscal_period_id)
  if signature_requests is None:
    signature_requests = await list_signature_requests(session, company_id, fiscal_period_id)
  if profile is None:
    profile = await get_annual_report_profile(session, company_id, fiscal_period_id)
  years = await repository.fiscal_years(session, company_id)
  year = next((each for each in years if each.id == str(fiscal_period_id)), None)
  if year is None:
    raise ValueError("Fiscal period not found")
  data, mapping, comparison = built.data, built.statements.mapping, built.statements.comparison
  period: IxbrlPeriod = {"start": year.period_start, "end": year.period_end}
  fb, disclosures = data["forvaltningsberattelse"], data["disclosures"]
  # A K3 year resolves to K3 AB risbs only while the K3 iXBRL document is switched on, else to a message that says what is and is not
  # possible.
  framework = data["accounting_framework"]
  entry_point = resolve_entry_point(framework, k3_enabled=k3_ixbrl_enabled())
  if "equity_specification" not in data:
    raise ValueError("The annual report carries no equity specification: build it with build_arsredovisning_report.")

  warnings: list[str] = []
  previous_period = _previous_period(comparison, warnings)
  warnings += mapping.warnings
  ranges: dict[str, IxbrlPeriod] = {each.name: {"start": each.period_start, "end": each.period_end} for each in reversed(years)}
  flerarsoversikt, flerars_perioder = _flerarsoversikt(data, mapping, period, previous_period, ranges, warnings)
  disposition = _resultatdisposition(data, proposed_dividend, warnings)

  # Every active signature request becomes a signer row (the board must appear in the document), but only a signed one has a date: legal
  # dates are never fabricated, and preflight 1214 blocks the submission until everyone has signed. The revisor's slots hold the
  # revisorspåteckning, not a signature of the årsredovisning (ABL 9 kap. 28 §): they never count as board signers (ÅRL 2 kap. 7 §), for
  # the datering or the intyg's signer.
  board, revisor_requests = split_roster(signature_requests)
  signers = [_signer(request) for request in board]
  if not signers:
    warnings.append(NO_SIGNERS_WARNING)
  if any(request["status"] != "signed" for request in board):
    warnings.append(NOT_ALL_SIGNED_WARNING)
  revisorspateckning = build_revisorspateckning(revisor_requests, profile)
  intyg = _faststallelseintyg(data, signers, undertecknare, today_iso or today_iso_stockholm(), warnings)

  previous_override = await get_medelantal_override(session, company_id, UUID(comparison.id)) if comparison else None
  medelantal: IxbrlMedelantal
  try:
    async with session.begin_nested():
      employees = await repository.employment_windows(session, company_id)
  except SQLAlchemyError:
    # The note already carries the year's override, and last year's manual figure is still worth showing.
    medelantal = _medelantal_of_note(data["noter"], previous_override)
  else:
    # Both years with the resolver the PDF note uses: a year's manual override wins, otherwise the FTE average over the employees.
    medelantal = {
      "current": resolve_medelantal_anstallda(disclosures["medelantal_anstallda_override"], employees, period["start"], period["end"]),
      "previous": resolve_medelantal_anstallda(previous_override, employees, previous_period["start"], previous_period["end"]) if previous_period else None,
    }

  ixbrl: IxbrlArsredovisningInput = {
    "company": {
      "name": data["company"]["name"],
      "org_number": data["company"]["org_number"],
      "registered_office": data["company"]["registered_office"],
    },
    "period": period,
    "previous_period": previous_period,
    "is_first_fiscal_year": is_first_fiscal_period(year.period_start, [each.period_start for each in years]),
    "rr": mapping.rr,
    "br": mapping.br,
    "totals": mapping.totals,
    "forvaltningsberattelse": {
      # The PDF's text, word for word: the fastställelseintyg attests that the electronic document matches the signed original.
      "allmant_om_verksamheten": fb["description"],
      "vasentliga_handelser": fb["important_events"],
      "flerarsoversikt": flerarsoversikt,
      "flerars_perioder": flerars_perioder,
      # From the report's specification of changes in equity, which reads the year's equity verifikat and ties every post to this mapping.
      "eget_kapital": asdict(k2_equity_table_input(data["equity_specification"])),
      "resultatdisposition": disposition,
      "kontrollbalansrakning_upprattad": fb["kontrollbalans_required"] is True,
    },
    "noter": [_note(note) for note in data["noter"]],
    "disclosures": _disclosures(built),
    "medelantal_anstallda": medelantal,
    "underskrifter": {
      "ort": data["company"]["registered_office"] or "",
      "dateringsdatum": arsredovisning_datering(signer["signed_date"] for signer in signers),
      "signers": signers,
      "har_vd": any(_VD_ROLE.search(signer["role"] or "") for signer in signers),
    },
    "faststallelseintyg": intyg,
    "programvara": {"namn": PROGRAMVARA_NAMN, "version": PROGRAMVARA_VERSION},
    "entry_point_id": entry_point.id,
    # The PDF statements come from the same K2 mapping, so its warnings overlap with the ones collected here.
    "warnings": list(dict.fromkeys([*data["warnings"], *warnings])),
  }
  # What follows is present only when it says something, so every other input keeps its content hash.
  if mapping.current_year_derived:
    ixbrl["year_not_closed"] = True
  if fb.get("flerarsoversikt_tkr") is True:
    ixbrl["forvaltningsberattelse"]["flerarsoversikt_tkr"] = True
  if revisorspateckning:
    ixbrl["revisorspateckning"] = asdict(revisorspateckning)
  if framework == "k3":
    ixbrl["k3"] = {
      "forvaltningsberattelse": k3_forvaltningsberattelse_items(data),
      "equity": k3_equity_input(data, mapping.br),
      "cash_flow": k3_cash_flow_input(data),
      "balance_sheet_source": k3_balance_sheet_source(mapping),
    }
  else:
    # The specification itself, per post and kind, so the document's table is the PDF's and tags every movement. The K2 table shows the
    # year only, so the jämförelseår is left out of what a version stores.
    ixbrl["forvaltningsberattelse"]["eget_kapital_specifikation"] = {**k3_equity_input(data, mapping.br, "k2"), "previous": None}
  return ixbrl


def _previous_period(comparison: ComparisonYear | None, warnings: list[str]) -> IxbrlPeriod | None:
  """The jämförelseår, when its trial balances loaded."""
  if comparison is None:
    return None
  if comparison.loaded:
    return {"start": comparison.period_start, "end": comparison.period_end}
  warnings.append(
    "Jämförelsesiffror kunde inte hämtas för föregående räkenskapsår: balans- och resultaträkning visas utan jämförelseår "
    + "(kontrollera-kod 3006/3007 kan utlösas)."
  )
  return None


def _flerarsoversikt(
  data: ArsredovisningData,
  mapping: K2MappingResult,
  period: IxbrlPeriod,
  previous: IxbrlPeriod | None,
  ranges: Mapping[str, IxbrlPeriod],
  warnings: list[str],
) -> tuple[list[FlerarsRow], list[IxbrlPeriod]]:
  """The PDF's rows newest first (they are oldest first there), each with the range of its räkenskapsår so the document can declare the
  contexts of the older columns; a year without a known range cannot be tagged and is left out."""
  matched = [(row, ranges[row["year"]]) for row in reversed(data["forvaltningsberattelse"]["flerarsoversikt"]) if row["year"] in ranges]
  # Column 0 must be the current period and column 1 the previous one: the document reuses their contexts. Anything else means the period
  # chain is inconsistent; drop the table rather than tag amounts against the wrong period.
  expected = [period, previous][: len(matched)]
  if any(want is not None and span["start"] != want["start"] for (_, span), want in zip(matched, expected, strict=False)):
    warnings.append("Flerårsöversikten kunde inte knytas till räkenskapsperioderna: tabellen utelämnas ur iXBRL-dokumentet.")
    return [], []
  rows: list[FlerarsRow] = [
    {
      "year": row["year"],
      "nettoomsattning": Decimal(whole(row["net_revenue"])),
      "resultat_efter_finansiella_poster": Decimal(whole(row["result_after_financial"])),
      "soliditet_pct": row["soliditet_pct"],
    }
    for row, _ in matched
  ]
  # The table repeats Nettoomsattning and ResultatEfterFinansiellaPoster in the RR's contexts, and repeated facts must be value-identical
  # or Bolagsverket rejects the filing (TA §2.7.3): the first two columns are taken from the very mapping this document tags. Older years
  # have no RR facts and keep the PDF's values.
  revenue, result = mapping.rr.get("Nettoomsattning"), mapping.totals.resultat_efter_finansiella_poster
  if rows:
    rows[0]["nettoomsattning"] = revenue.current if revenue else _ZERO
    rows[0]["resultat_efter_finansiella_poster"] = result.current
  if len(rows) > 1 and previous:
    rows[1]["nettoomsattning"] = (revenue.previous if revenue else None) or _ZERO
    rows[1]["resultat_efter_finansiella_poster"] = result.previous or _ZERO
  return rows, [span for _, span in matched]


def _resultatdisposition(data: ArsredovisningData, proposed_dividend: Decimal | None, warnings: list[str]) -> Resultatdisposition:
  """BalanseratResultat is tagged in the BR and the equity table for the same context, so the row must carry the identical value: fri
  överkursfond (2097) is a row of its own."""
  fb = data["forvaltningsberattelse"]
  amounts = fb["resultatdisposition_amounts"]
  dividend = Decimal(stated_dividend(fb["proposed_dividend"] if proposed_dividend is None else proposed_dividend))
  total = round_whole(amounts["total"])
  # With no dividend proposed and a negative free equity there is nothing to warn about.
  if dividend > 0 and dividend > total:
    warnings.append(f"Föreslagen utdelning ({plain(dividend)} kr) överstiger fritt eget kapital ({plain(total)} kr).")
  return {
    "balanserat_resultat": round_whole(amounts["retained_earnings"]),
    "overkursfond": round_whole(amounts["share_premium_reserve"]),
    "arets_resultat": round_whole(amounts["current_year_result"]),
    "summa": total,
    "utdelning": dividend,
    "balanseras_i_ny_rakning": total - dividend,
    # The report's own sentence states the dividend this document states, also for a live draft filed with another dividend. A sentence
    # the board wrote stays as written.
    "kommentar": disposition_text(fb["resultatdisposition"], proposed_dividend=dividend, total=total) or None,
  }


def _signer(request: Mapping[str, Any]) -> IxbrlSigner:
  first_name, last_name = split_name(request["signer_name"])
  return {
    "first_name": first_name,
    "last_name": last_name,
    "role": request["role"] or None,
    "signed_date": signature_date(request["signed_at"]),
  }


def _faststallelseintyg(
  data: ArsredovisningData, signers: Sequence[IxbrlSigner], undertecknare: "CertificateSigner | None", today: str, warnings: list[str]
) -> IxbrlFaststallelseintyg:
  """A missing AGM date is never replaced with today's: the document renders a placeholder and preflight 1103 blocks filing."""
  fb = data["forvaltningsberattelse"]
  if not fb["agm_date"]:
    warnings.append(AGM_DATE_MISSING_WARNING)
  if not fb["agm_disposition_outcome"]:
    warnings.append(AGM_DECISION_MISSING_WARNING)
  if undertecknare:
    first_name, last_name, role = undertecknare.first_name, undertecknare.last_name, undertecknare.role
  elif signers:
    first_name, last_name = signers[0]["first_name"], signers[0]["last_name"]
    role = signers[0]["role"] or "Styrelseledamot"
  else:
    first_name, last_name, role = "", "", "Styrelseledamot"
  if not first_name:
    warnings.append("Undertecknare av fastställelseintyget saknas (kontrollera-kod 1169).")
  return {
    "arsstamma_datum": fb["agm_date"],
    "resultatdisposition_outcome": fb["agm_disposition_outcome"],
    "resultatdisposition_decision": fb["agm_disposition_decision"],
    "signer_first_name": first_name,
    "signer_last_name": last_name,
    "signer_role": role,
    "genererat_datum": today,
  }


def _medelantal_of_note(noter: Sequence[NoteEntry], previous: int | None) -> IxbrlMedelantal:
  """The FTE figure as the medelantal note states it ("... uppgått till X."), 0 when it states none."""
  note = next((note for note in noter if _MEDELANTAL_TITLE.search(note["title"])), None)
  figure = _MEDELANTAL_FIGURE.search(note["body"]) if note else None
  value = js_to_number(figure[1].replace(",", ".", 1)) if figure else 0
  return {"current": value if math.isfinite(value) else 0, "previous": previous}


def _note(note: NoteEntry) -> IxbrlNote:
  item: IxbrlNote = {"number": note["number"], "title": note["title"], "body": note["body"]}
  if fixed_assets := note.get("fixedAssets"):
    item["fixed_assets"] = fixed_assets
  if principles := note.get("depreciationPrinciples"):
    item["depreciation_principles"] = principles
  return item


def _disclosures(built: ArsredovisningBuild) -> IxbrlDisclosures:
  """The manual text, else what the registers in Avtal och åtaganden say, else "Inga.": the same resolution as the PDF notes."""
  manual, share_capital = built.data["disclosures"], built.share_capital
  texts = effective_disclosure_texts(manual, manual.get("from_registers"))
  parent_company = None
  if name := texts["parent_company_name"]:
    org_number, city = texts["parent_company_org_number"], texts["parent_company_city"]
    parent_company = f"Moderföretag: {name}."
    parent_company += f" Organisationsnummer: {org_number}." if org_number else ""
    parent_company += f" Säte: {city}." if city else ""
  return {
    "long_term_debt_over_five_years": manual["long_term_debt_over_five_years"] or _ZERO,
    "securities_pledged": texts["securities_pledged"] or "Inga.",
    "contingent_liabilities": texts["contingent_liabilities"] or "Inga.",
    "parent_company": parent_company,
    "aktiekapital_not": {"aktiekapital": share_capital.aktiekapital, "antal_aktier": share_capital.antal_aktier} if share_capital else None,
  }
