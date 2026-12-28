"""Local checks of a momsdeklaration before it goes to Skatteverket (port of src/lib/reports/vat-declaration-checks.ts).

Skatteverket's validation only confirms that the payload is arithmetically consistent, not that it reflects the books: a
declaration of zeros validates. These catch what "Validera" let through: one half of a pair booked without the other
(reverse charge rutor 20-24 / 30-32 and its input on 2645/2647, import ruta 50 / 60-62, sales 05-08 / 10-12), and
Skatteverket's own formal checks FK001-FK006, which test presence whatever the sign. An ERROR blocks "Skicka"; a WARNING
is shown and the user may go on.

The comparisons run on the TS's doubles, so a threshold falls on the same side as in Accounted; no amount is returned.
"""

import math
from collections.abc import Mapping, Sequence
from typing import Any, Literal, NotRequired, TypedDict, get_args

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.bookkeeping.kontantmetod_cutoff_texts import legacy_kontantmetod_vandning_warning
from api.common.format import format_amount, format_whole_kr
from api.common.shared_types import KontantmetodCutoffVatFacts, VatAccountWithoutRuta, VatRevenueAccountWithoutRuta
from api.money import js_math_round, to_double

type VatDeclarationCheckCode = Literal[
  "RC_BASIS_MISSING",
  "RC_OUTPUT_MISSING",
  "RC_INPUT_VAT_MISMATCH",
  "SUMMA_MOMS_DRIFT",
  "TAXABLE_SALES_WITHOUT_OUTPUT",
  "IMPORT_BASE_WITHOUT_OUTPUT",
  "IMPORT_OUTPUT_WITHOUT_BASE",
  "OUTPUT_VAT_WITHOUT_SALES_BASE",
  "SALES_OUTPUT_VAT_SHORTFALL",
  "REVENUE_ACCOUNT_WITHOUT_RUTA",
  "VAT_ACCOUNT_WITHOUT_RUTA",
]
VAT_DECLARATION_CHECK_CODES: tuple[VatDeclarationCheckCode, ...] = get_args(VatDeclarationCheckCode.__value__)


class VatDeclarationCheckContext(TypedDict, total=False):
  """What the rutor alone cannot carry, under the declaration's own keys. An absent field keeps its check silent."""

  revenueAccountsWithoutRuta: Sequence[VatRevenueAccountWithoutRuta]
  vatAccountsWithoutRuta: Sequence[VatAccountWithoutRuta]
  kontantmetodCutoff: KontantmetodCutoffVatFacts | None


class VatDeclarationCheck(TypedDict):
  """A finding. `message` is Swedish and shown as it is, `detail` the figures and rule behind it; `belowOneKrona` is set
  when the moms of a pair is booked but holds öre only, so it files as 0 kr and no verifikat is to be corrected (crm#1822)."""

  code: VatDeclarationCheckCode | Literal["KONTANTMETOD_CUTOFF_INCOMPLETE", "LEGACY_KONTANTMETOD_VANDNING"]
  status: Literal["ERROR", "WARNING"]
  message: str
  detail: NotRequired[str]
  rutor: NotRequired[list[str]]
  belowOneKrona: NotRequired[Literal[True]]


type _Rutor = Mapping[str, float]

_SALES_BASE = ("ruta05", "ruta06", "ruta07", "ruta08")
_SALES_OUTPUT = ("ruta10", "ruta11", "ruta12")
_RC_BASIS = ("ruta20", "ruta21", "ruta22", "ruta23", "ruta24")
_RC_OUTPUT = ("ruta30", "ruta31", "ruta32")
_IMPORT_OUTPUT = ("ruta60", "ruta61", "ruta62")
_SALES = (*_SALES_BASE, *_SALES_OUTPUT)
_REVERSE_CHARGE = (*_RC_BASIS, *_RC_OUTPUT)
_IMPORT = ("ruta50", *_IMPORT_OUTPUT)

# Rounding scrap never trips a check.
_EPS = 0.5
_ACCOUNTS_NAMED_MAX = 5

# The deductible input half of a reverse-charge purchase: 2645 (förvärv från utlandet) and 2647 (i Sverige). The other
# ruta 48 accounts are not reverse charge; counting them would hide a missing half.
_RC_INPUT_ACCOUNTS = (
  resolve_account_role(PINNED_JURISDICTION, "input_vat_reverse_charge_foreign"),
  resolve_account_role(PINNED_JURISDICTION, "input_vat_reverse_charge_domestic"),
)

_BELOW_ONE_KRONA_FILED_AS_ZERO = "Momsdeklarationen lämnas i hela kronor och öretal faller bort, så"
# No advice on which amounts to file instead: that is a tax judgment the product has not made (crm#1822).
_BELOW_ONE_KRONA_WHAT_NOW = (
  "Det är avrundningen till hela kronor som tömmer rutorna: momsen saknas inte i bokföringen, och "
  + "inget verifikat ska rättas för det här. Perioden kan inte lämnas till Skatteverket från Fortknox "
  + "med de här beloppen. Kontakta Skatteverket om hur perioden ska redovisas."
)


def _sum(rutor: _Rutor, keys: Sequence[str]) -> float:
  """Left to right, as the TS adds: Python's sum() compensates."""
  total = 0.0
  for key in keys:
    total += rutor[key]
  return total


def _implied_base(rutor: _Rutor, moms: Sequence[str]) -> float:
  """basbelopp = moms / sats over a moms group, ordered 25 %, 12 %, 6 % as every group on the form is."""
  return rutor[moms[0]] / 0.25 + rutor[moms[1]] / 0.12 + rutor[moms[2]] / 0.06


def _tolerance(expected: float) -> float:
  """Per-voucher öre rounding grows with the voucher count: 0.5 % with a 1 kr floor hides no missing voucher."""
  return max(1.0, expected * 0.005)


def _trunc(amount: float) -> float:
  """Math.trunc, its -0 kept."""
  return math.copysign(float(math.trunc(amount)), amount)


def _whole(amount: float) -> str:
  return format_whole_kr(js_math_round(amount))


def _files_amount(amount: float) -> bool:
  """Whether a ruta files an amount as Skatteverket reads it ("om belopp anges"): any whole krona, negative included."""
  return math.trunc(amount) != 0


def _any_filed(rutor: _Rutor, keys: Sequence[str]) -> bool:
  return any(_files_amount(rutor[key]) for key in keys)


def _filed_rutor_text(rutor: _Rutor, keys: Sequence[str]) -> str:
  """The filed whole kronor of the rutor that carry any: "ruta 30 -1 000 kr"."""
  return ", ".join(f"ruta {key[4:]} {format_whole_kr(_trunc(rutor[key]))} kr" for key in keys if _files_amount(rutor[key]))


def _vat_below_one_krona_text(rutor: _Rutor, base: float, moms: Sequence[str]) -> str | None:
  """The moms of a pair as booked ("ruta 30 0,75 kr") when every ruta holds öre only and the base agrees with it, so it
  files as nothing. None otherwise: moms that is absent, or far too small for the base, is a bookkeeping matter."""
  held = [key for key in moms if js_math_round(rutor[key] * 100) != 0]
  if not held or _any_filed(rutor, moms) or abs(base - _implied_base(rutor, moms)) > 1:
    return None
  return ", ".join(f"ruta {key[4:]} {format_amount(rutor[key])} kr" for key in held)


def _named_accounts(accounts: Sequence[VatRevenueAccountWithoutRuta] | Sequence[VatAccountWithoutRuta]) -> str:
  """The first five accounts with their amounts, then how many more."""
  named = ", ".join(
    f"{a['account_number']} {a['account_name']} ({format_amount(a['amount'])} kr)"
    if a["account_name"]
    else f"{a['account_number']} ({format_amount(a['amount'])} kr)"
    for a in accounts[:_ACCOUNTS_NAMED_MAX]
  )
  rest = len(accounts) - _ACCOUNTS_NAMED_MAX
  return f"{named} och {rest} till" if rest > 0 else named


def kontantmetod_cutoff_findings(facts: KontantmetodCutoffVatFacts | None) -> list[VatDeclarationCheck]:
  """kontantmetodCutoffFindings: under kontantmetoden the moms on invoices unpaid at the fiscal year end belongs to the
  period holding the year end (BFL 5 kap 2 §). Filed before the cut-off is posted, it is missing (#3440). Never an ERROR."""
  if not facts:
    return []
  findings: list[VatDeclarationCheck] = []
  rutor = ("ruta05", "ruta10", "ruta11", "ruta12", "ruta48")
  if facts.get("unavailable"):
    findings.append(
      {
        "code": "KONTANTMETOD_CUTOFF_INCOMPLETE",
        "status": "WARNING",
        "message": "Kontrollen av kontantmetodens bokslutsavgränsning kunde inte köras, så vi vet inte om "
        + "momsen på fakturor som var obetalda vid räkenskapsårets slut finns med i perioden. "
        + "Ladda om sidan för att försöka igen.",
        "rutor": [*rutor],
      }
    )
  findings.extend(
    {
      "code": "KONTANTMETOD_CUTOFF_INCOMPLETE",
      "status": "WARNING",
      "message": f"Perioden innehåller räkenskapsårets slut {year_end['period_end']}, och kontantmetodens "
      + "bokslutsavgränsning för året är inte klar. Momsen på kund- och leverantörsfakturor som "
      + "var obetalda vid årets slut ska redovisas i den här perioden. Bokför avgränsningen före "
      + "inlämning; bokförs den efteråt behöver en rättad momsdeklaration lämnas för perioden.",
      "detail": "Med kontantmetoden (bokslutsmetoden) bokförs obetalda fakturor vid räkenskapsårets utgång "
      + "(BFL 5 kap 2 §), och momsen på dem hör till den sista momsperioden det året. "
      + "Varningen hindrar inte inlämning.",
      "rutor": [*rutor],
    }
    for year_end in facts["incompleteYearEnds"]
  )
  legacy = legacy_kontantmetod_vandning_warning(facts["legacyCutoffPeriodEnds"])
  if legacy:
    findings.append({"code": "LEGACY_KONTANTMETOD_VANDNING", "status": "WARNING", "message": legacy, "rutor": [*rutor]})
  return findings


def revenue_account_without_ruta_finding(accounts: Sequence[VatRevenueAccountWithoutRuta]) -> VatDeclarationCheck:
  """revenueAccountWithoutRutaFinding (#3387): revenue on a class 3 account the declaration cannot classify reaches no
  ruta, while its moms on 2611/2621/2631 reaches rutor 10-12. Never an ERROR: the account may be momsfri or no sale."""
  named = _named_accounts(accounts)
  lead = (
    f"Intäktskontot {named} saknar momskod och momssats, så beloppet kommer inte med i någon ruta."
    if len(accounts) == 1
    else f"{len(accounts)} intäktskonton saknar momskod och momssats, så beloppen kommer inte med i någon ruta: {named}."
  )
  return {
    "code": "REVENUE_ACCOUNT_WITHOUT_RUTA",
    "status": "WARNING",
    "message": f"{lead} Är det momspliktig försäljning blir ruta 05 för låg, medan momsen på "
    + "2611/2621/2631 ändå redovisas i ruta 10-12. Ange momskod på kontot i Kontoplanen, "
    + "till exempel Försäljning Sverige, 25 % (ruta 05) eller Momsfri försäljning (ruta 42). "
    + "Avser kontot inte försäljning, sätt momssats 0 % på kontot.",
    "detail": "Deklarationen tar med ett intäktskonto (klass 3) när kontot har en momskod, en "
    + "momssats på 25, 12 eller 6 % eller en fast ruta enligt BAS, till exempel 3001 i "
    + "ruta 05. De här kontona "
    + "har ingetdera, och deklarationen gissar inte ruta 05 eftersom kontot lika gärna kan "
    + "avse momsfri försäljning. Utgående moms följer däremot kontonumret (2611/2621/2631 "
    + "till ruta 10-12), så moms att betala (ruta 49) påverkas inte, bara "
    + "försäljningsunderlaget. Varningen hindrar inte inlämning.",
    "rutor": ["ruta05", "ruta42"],
  }


def vat_account_without_ruta_finding(accounts: Sequence[VatAccountWithoutRuta]) -> VatDeclarationCheck:
  """vatAccountWithoutRutaFinding: moms on an account (2610-2649) no ruta reads, typically from a chart older than BAS
  2026 brought in by an import. Never an ERROR: the right ruta depends on the account's use, and OSS belongs on none."""
  named = _named_accounts(accounts)
  lead = (
    f"Momskontot {named} hör inte till någon ruta, så momsen på kontot kommer inte med i deklarationen."
    if len(accounts) == 1
    else f"{len(accounts)} momskonton hör inte till någon ruta, så momsen på dem kommer inte med i deklarationen: {named}."
  )
  return {
    "code": "VAT_ACCOUNT_WITHOUT_RUTA",
    "status": "WARNING",
    "message": f"{lead} Ange momsruta på kontot i Kontoplanen, till exempel ruta 30 för utgående moms vid "
    + "omvänd betalningsskyldighet 25 % eller ruta 48 för ingående moms. Ska momsen på kontot "
    + "inte redovisas i momsdeklarationen, till exempel OSS, markera varningen som granskad.",
    "detail": "Deklarationen läser momskontona i BAS 2026 (till exempel 2611, 2614 och 2641) och de "
    + "momskonton som har en egen momsruta. De här kontona finns i äldre kontoplaner, ofta med "
    + "från en import, och har ingetdera. Momsen på dem kommer därför varken med i rutorna eller "
    + "i momsredovisningen, och moms att betala (ruta 49) blir fel med beloppet om det inte tar "
    + "ut sig mot ett annat sådant konto. Varningen hindrar inte inlämning.",
    "rutor": ["ruta49"],
  }


def _import_base_presence_finding(base: float, moms_below_one_krona: str | None) -> VatDeclarationCheck:
  """FK005 by presence: ruta 50 filed, rutor 60-62 empty (crm#1348)."""
  lead = f"Ruta 50 (beskattningsunderlag vid import) är {format_whole_kr(_trunc(base))} kr"
  if moms_below_one_krona:
    return {
      "code": "IMPORT_BASE_WITHOUT_OUTPUT",
      "status": "ERROR",
      "message": f"{lead}. Importmomsen på beloppet är bokförd "
      + f"({moms_below_one_krona}) men är under en krona. {_BELOW_ONE_KRONA_FILED_AS_ZERO} rutorna 60-62 "
      + "(utgående moms på import) blir tomma i det som lämnas. Då tar Skatteverket inte emot "
      + "deklarationen (kontroll FK005): finns ett belopp i ruta 50 måste det finnas ett i någon av "
      + f"rutorna 60-62. {_BELOW_ONE_KRONA_WHAT_NOW}",
      "rutor": [*_IMPORT],
      "belowOneKrona": True,
    }
  cause = (
    "Ett negativt underlag uppstår när ett tidigare importköp krediteras eller "
    + "flyttas från 4545/4546/4547 till ett annat konto utan att importmomsen på "
    + "2615/2625/2635 och 2645 rättas i samma verifikation. Var importen rätt bokförd, "
    + "återför rättelsen med storno. Var köpet aldrig en import, rätta hela importen, "
    + "underlag och importmoms, i den period där den redovisades och lämna en rättad "
    + "momsdeklaration för den perioden."
    if base < 0
    else "Kontrollera att importmoms är bokförd på 2615/2625/2635 för varje import."
  )
  return {
    "code": "IMPORT_BASE_WITHOUT_OUTPUT",
    "status": "ERROR",
    "message": f"{lead} men rutorna 60-62 (utgående "
    + "moms på import) är tomma. Då tar Skatteverket inte emot deklarationen (kontroll "
    + f"FK005): finns ett belopp i ruta 50 måste det finnas ett i någon av rutorna 60-62. {cause}",
    "rutor": [*_IMPORT],
  }


def _import_output_presence_finding(moms: float) -> VatDeclarationCheck:
  """FK006 by presence: rutor 60-62 filed, ruta 50 empty (crm#1348)."""
  cause = (
    "Negativ importmoms utan underlag uppstår när importmomsen på 2615/2625/2635 "
    + "krediteras eller rättas utan att underlaget på 4545/4546/4547 följer med. Rätta "
    + "underlag och importmoms i samma verifikation, i den period där importen redovisades."
    if moms < 0
    else "Kontrollera att tullvärdesunderlaget är bokfört på 4545/4546/4547 för varje import."
  )
  return {
    "code": "IMPORT_OUTPUT_WITHOUT_BASE",
    "status": "ERROR",
    "message": f"Rutorna 60-62 (utgående moms på import) har belopp, sammanlagt {format_whole_kr(_trunc(moms))} kr, "
    + "men ruta 50 (beskattningsunderlag "
    + "vid import) är tom. Då tar Skatteverket inte emot deklarationen (kontroll FK006): "
    + f"finns ett belopp i någon av rutorna 60-62 måste det finnas ett i ruta 50. {cause}",
    "rutor": [*_IMPORT],
  }


class _Side(TypedDict):
  """One side of a pair: how the message names it and its rutor, "05-08"."""

  label: str
  rutor: str


def _pair_presence_finding(
  code: VatDeclarationCheckCode,
  rule: str,
  filed: _Side,
  filed_text: str,
  empty: _Side,
  cause: str,
  rutor: Sequence[str],
  moms_below_one_krona: str | None = None,
) -> VatDeclarationCheck:
  """FK001-FK004 as Skatteverket checks them: one side files an amount and the other none, whatever the sign. Reached
  only when the ordinary check for the same direction is silent: a negative side, two rutor netting to zero, or a
  counterpart of öre only. `cause` is the likely cause and its fix."""
  detail = (
    f"Skatteverkets formella kontroll {rule} prövar om ett belopp anges, oavsett tecken, i hela "
    + "kronor så som deklarationen lämnas (Tjänstebeskrivning API Momsdeklaration, avsnitt 4.1.1.5). "
    + "Öretal faller bort, så ett belopp under en krona räknas inte."
  )
  lead = f"{filed['label']} (ruta {filed['rutor']}) har belopp ({filed_text})"
  refused = (
    f"Då tar Skatteverket inte emot deklarationen (kontroll {rule}): finns ett belopp i någon av rutorna "
    + f"{filed['rutor']} måste det finnas ett i någon av rutorna {empty['rutor']}."
  )
  if moms_below_one_krona:
    return {
      "code": code,
      "status": "ERROR",
      "message": f"{lead}. Momsen på beloppet är bokförd ({moms_below_one_krona}) men är under en krona. "
      + f"{_BELOW_ONE_KRONA_FILED_AS_ZERO} {empty['label']} (ruta {empty['rutor']}) blir tomma i det som lämnas. "
      + f"{refused} {_BELOW_ONE_KRONA_WHAT_NOW}",
      "detail": detail,
      "rutor": [*rutor],
      "belowOneKrona": True,
    }
  return {
    "code": code,
    "status": "ERROR",
    "message": f"{lead}, men {empty['label']} (ruta {empty['rutor']}) är tomma. {refused} {cause}",
    "detail": detail,
    "rutor": [*rutor],
  }


def _reverse_charge_input_vat(totals: Mapping[str, Mapping[str, Any]]) -> float:
  """The period's debit balance on 2645 and 2647."""
  balance = 0.0
  for account in _RC_INPUT_ACCOUNTS:
    if account in totals:
      balance += to_double(totals[account]["debit"]) - to_double(totals[account]["credit"])
  return js_math_round(balance * 100) / 100


def _reverse_charge_findings(rutor: _Rutor, totals: Mapping[str, Mapping[str, Any]] | None) -> list[VatDeclarationCheck]:
  """Rutor 20-24 against 30-32 in both directions, then the input half on 2645/2647. Compared in proportion: a test of
  presence clears as soon as one voucher carries its pair."""
  findings: list[VatDeclarationCheck] = []
  output, basis = _sum(rutor, _RC_OUTPUT), _sum(rutor, _RC_BASIS)
  expected = _implied_base(rutor, _RC_OUTPUT)
  tolerance = _tolerance(expected)
  basis_filed, output_filed = _any_filed(rutor, _RC_BASIS), _any_filed(rutor, _RC_OUTPUT)

  if output > _EPS and basis + tolerance < expected:
    findings.append(
      {
        "code": "RC_BASIS_MISSING",
        "status": "ERROR",
        "message": "Omvänd moms utan underlag: momsen finns i ruta 30-32 men cirka "
        + f"{_whole(expected - basis)} kr saknas i ruta 20-24. Korrigera "
        + "verifikationerna nedan så läggs underlaget till, inga belopp ändras "
        + "(Skatteverkets felkod FK004).",
        "detail": "Den utgående momsen på inköp (ruta 30-32) motsvarar ett basbelopp "
        + f"på cirka {_whole(expected)} kr, "
        + "men ruta 20-24 innehåller bara "
        + f"{_whole(basis)} kr. Skatteverket "
        + "kräver att båda sidor finns med (ML 13 kap; SKV felkod FK004): "
        + "leverantörsfakturor med omvänd skattskyldighet bokförs med "
        + "basbelopp på 44xx/45xx-konton.",
        "rutor": [*_REVERSE_CHARGE],
      }
    )
  elif output_filed and not basis_filed:
    findings.append(
      _pair_presence_finding(
        "RC_BASIS_MISSING",
        "FK004",
        {"label": "Utgående moms på inköp", "rutor": "30-32"},
        _filed_rutor_text(rutor, _RC_OUTPUT),
        {"label": "rutorna för inköp med omvänd betalningsskyldighet", "rutor": "20-24"},
        "Negativ fiktiv moms utan underlag uppstår när den fiktiva momsen på 2614/2624/2634 "
        + "krediteras eller rättas utan att underlaget på 44xx/45xx följer med. Rätta underlag och "
        + "fiktiv moms i samma verifikation, i den period där inköpet redovisades."
        if output < 0
        else "Kontrollera att varje inköp med fiktiv moms på 2614/2624/2634 har sitt underlag på 44xx/45xx.",
        _REVERSE_CHARGE,
      )
    )

  if basis > _EPS and basis > expected + tolerance:
    findings.append(
      {
        "code": "RC_OUTPUT_MISSING",
        "status": "ERROR",
        "message": "Basbeloppet för omvänd skattskyldighet (ruta 20-24) är större än "
        + "vad den utgående momsen (ruta 30-32) motsvarar. Vid omvänd "
        + "skattskyldighet måste köparen redovisa både underlag och fiktiv "
        + "moms (ML 13 kap). Kontrollera att fiktiv moms är bokförd på "
        + "2614/2624/2634 för varje inköp, och att inget inköp har ett "
        + "basbelopp på 44xx/45xx bredvid ett konto vars momskod i kontoplanen "
        + "redan redovisar ruta 20-24: då räknas inköpet två gånger och "
        + "basbeloppet ska bort med rättelse eller storno.",
        "rutor": [*_REVERSE_CHARGE],
      }
    )
  elif basis_filed and not output_filed:
    findings.append(
      _pair_presence_finding(
        "RC_OUTPUT_MISSING",
        "FK003",
        {"label": "Inköpen med omvänd betalningsskyldighet", "rutor": "20-24"},
        _filed_rutor_text(rutor, _RC_BASIS),
        {"label": "rutorna för utgående moms på inköp", "rutor": "30-32"},
        "Ett negativt underlag uppstår när ett tidigare inköp med omvänd skattskyldighet krediteras "
        + "eller flyttas från 44xx/45xx till ett annat konto utan att den fiktiva momsen på "
        + "2614/2624/2634 och 2645/2647 rättas i samma verifikation. Var inköpet rätt bokfört, återför "
        + "rättelsen med storno. Var köpet aldrig omvänd skattskyldighet, rätta hela inköpet, underlag "
        + "och fiktiv moms, i den period där det redovisades och lämna en rättad momsdeklaration för den perioden."
        if basis < 0
        else "Kontrollera att fiktiv moms är bokförd på 2614/2624/2634 för varje inköp med omvänd skattskyldighet.",
        _REVERSE_CHARGE,
        _vat_below_one_krona_text(rutor, basis, _RC_OUTPUT),
      )
    )

  # The engine books both halves of the fiktiv moms at the same amount, so with full avdragsrätt they match and need no
  # percentage. Ruta 48 also holds ordinary input VAT, which hides a missing half: it is only the fallback without totals.
  input_vat = None if totals is None else _reverse_charge_input_vat(totals)
  floor = rutor["ruta48"] if input_vat is None else input_vat
  if output > _EPS and floor + _EPS < output:
    findings.append(
      {
        "code": "RC_INPUT_VAT_MISMATCH",
        "status": "WARNING",
        "message": "Utgående moms på omvänd skattskyldighet (ruta 30-32) är högre än "
        + "avdragsgill ingående moms (ruta 48). Vid full avdragsrätt ska "
        + "beräknad ingående moms (2645/2647) nolla ut den fiktiva utgående "
        + "momsen. Kontrollera att 2645/2647 är bokförd för varje 2614/2624/2634-rad."
        if input_vat is None
        else "Utgående moms på omvänd skattskyldighet (ruta 30-32) är "
        + f"{_whole(output)} kr, men den beräknade "
        + "ingående momsen på 2645/2647 är bara "
        + f"{_whole(input_vat)} kr: cirka "
        + f"{_whole(output - floor)} kr saknas. Vid full avdragsrätt "
        + "ska 2645 (förvärv från utlandet) eller 2647 (omvänd skattskyldighet "
        + "i Sverige) nolla ut den fiktiva utgående momsen; annars betalar du "
        + "in moms som du hade rätt att dra av. Kontrollera att en ingående rad "
        + "finns för varje 2614/2624/2634-rad. Är avdragsrätten begränsad "
        + "(blandad verksamhet, personbil, representation) är skillnaden "
        + "korrekt och kan lämnas som den är.",
        "rutor": [*_RC_OUTPUT, "ruta48"],
      }
    )
  return findings


def _sales_findings(rutor: _Rutor) -> list[VatDeclarationCheck]:
  """Rutor 05-08 against 10-12. The ERRORs are binary on purpose, unlike the other two pairs: VMB, frivillig uthyrning
  and a revenue account chosen on an invoice line put moms in rutor 10-12 whose base is elsewhere, and a hand-booked
  upplupen intäkt or periodisering parts the two in time, so a proportional ERROR would block correct declarations."""
  findings: list[VatDeclarationCheck] = []
  base, output = _sum(rutor, _SALES_BASE), _sum(rutor, _SALES_OUTPUT)
  base_filed, output_filed = _any_filed(rutor, _SALES_BASE), _any_filed(rutor, _SALES_OUTPUT)

  if base > _EPS and output <= _EPS:
    findings.append(
      {
        "code": "TAXABLE_SALES_WITHOUT_OUTPUT",
        "status": "ERROR",
        "message": "Du har redovisat momspliktig försäljning (ruta 05-08) men ingen "
        + "utgående moms (ruta 10-12). Skatteverket kräver att momspliktig "
        + "försäljning kombineras med utgående moms. Kontrollera att VAT-rader "
        + "är bokförda på 2611/2621/2631, eller flytta intäkterna till rätt "
        + "momsfri ruta (35/36/39/40) om de inte är momspliktiga.",
        "rutor": [*_SALES],
      }
    )
  elif base_filed and not output_filed:
    findings.append(
      _pair_presence_finding(
        "TAXABLE_SALES_WITHOUT_OUTPUT",
        "FK001",
        {"label": "Den momspliktiga försäljningen", "rutor": "05-08"},
        _filed_rutor_text(rutor, _SALES_BASE),
        {"label": "rutorna för utgående moms", "rutor": "10-12"},
        "Negativ försäljning utan utgående moms uppstår när en tidigare försäljning krediteras eller "
        + "flyttas från försäljningskontot utan att momsen på 2611/2621/2631 följer med, till exempel "
        + "en kreditfaktura bokförd utan moms. Rätta försäljning och moms i samma verifikation, i den "
        + "period där försäljningen redovisades."
        if base < 0
        else "Kontrollera att utgående moms är bokförd på 2611/2621/2631, eller flytta intäkterna till rätt "
        + "momsfri ruta (35/36/39/40/42) om de inte är momspliktiga.",
        _SALES,
        _vat_below_one_krona_text(rutor, base, _SALES_OUTPUT),
      )
    )

  if output > _EPS and base <= _EPS:
    findings.append(
      {
        "code": "OUTPUT_VAT_WITHOUT_SALES_BASE",
        "status": "ERROR",
        "message": "Du har redovisat utgående moms (ruta 10-12) men ingen momspliktig "
        + "försäljning (ruta 05-08). Skatteverket kräver att utgående moms "
        + "matchas med ett försäljningsunderlag. Kontrollera att momspliktiga "
        + "intäktskonton är bokförda för varje momsrad. Om ett försäljningskonto "
        + 'saknas i ruta 05, kontrollera att kontots "Standard moms" är rätt '
        + "inställd i kontoplanen.",
        "rutor": [*_SALES],
      }
    )
  elif output_filed and not base_filed:
    findings.append(
      _pair_presence_finding(
        "OUTPUT_VAT_WITHOUT_SALES_BASE",
        "FK002",
        {"label": "Den utgående momsen", "rutor": "10-12"},
        _filed_rutor_text(rutor, _SALES_OUTPUT),
        {"label": "rutorna för momspliktig försäljning", "rutor": "05-08"},
        "Negativ utgående moms utan försäljning uppstår när momsen på 2611/2621/2631 krediteras eller "
        + "rättas utan att försäljningen på intäktskontot följer med, eller när en kreditfaktura bokförs "
        + "på ett intäktskonto som inte redovisas i ruta 05. Rätta försäljning och moms i samma "
        + "verifikation, eller ange momskod på intäktskontot i Kontoplanen."
        if output < 0
        else "Kontrollera att momspliktiga intäktskonton är bokförda för varje momsrad och att kontots \"Standard moms\" är rätt inställd i kontoplanen.",
        _SALES,
      )
    )

  # This direction can be compared in proportion, as a WARNING: what parts the sides above only adds to the output, except
  # an upplupen intäkt or a periodisering booked by hand, which the message names.
  expected = _implied_base(rutor, _SALES_OUTPUT)
  if output > _EPS and base > expected + _tolerance(expected):
    findings.append(
      {
        "code": "SALES_OUTPUT_VAT_SHORTFALL",
        "status": "WARNING",
        "message": "Den momspliktiga försäljningen (ruta 05-08) är "
        + f"{_whole(base)} kr, men den "
        + "utgående momsen (ruta 10-12) motsvarar bara ett underlag på cirka "
        + f"{_whole(expected)} kr: cirka "
        + f"{_whole(base - expected)} kr av försäljningen saknar "
        + "utgående moms. Kontrollera att momsrader (2611/2621/2631) är "
        + "bokförda för varje intäktsrad, eller flytta momsfri försäljning till "
        + "rätt ruta (35/36/39/40). Kommer skillnaden från en upplupen intäkt "
        + "(17xx) eller en periodisering som lagts upp för hand är den korrekt "
        + "(momsen redovisas i fakturamånaden, intäkten löpande) och varningen "
        + "kan lämnas utan åtgärd.",
        "rutor": [*_SALES],
      }
    )
  return findings


def _import_findings(rutor: _Rutor) -> list[VatDeclarationCheck]:
  """Ruta 50 against 60-62 (FK005, FK006), in proportion as the reverse-charge pair: 4545/4546/4547 and 2615/2625/2635
  are the only accounts of the two sides, so basbelopp = importmoms / sats is exact."""
  findings: list[VatDeclarationCheck] = []
  base, output = rutor["ruta50"], _sum(rutor, _IMPORT_OUTPUT)
  expected = _implied_base(rutor, _IMPORT_OUTPUT)
  tolerance = _tolerance(expected)
  base_filed, output_filed = _files_amount(base), _any_filed(rutor, _IMPORT_OUTPUT)

  if base > _EPS and base > expected + tolerance:
    findings.append(
      {
        "code": "IMPORT_BASE_WITHOUT_OUTPUT",
        "status": "ERROR",
        "message": f"Importunderlaget (ruta 50) är {_whole(base)} kr, "
        + "men den utgående importmomsen (ruta 60-62) motsvarar bara ett "
        + f"underlag på cirka {_whole(expected)} kr: "
        + f"cirka {_whole(base - expected)} kr av underlaget saknar "
        + "utgående moms. Skatteverket kräver båda. Kontrollera att importmoms "
        + "är bokförd på 2615/2625/2635 för varje import.",
        "rutor": [*_IMPORT],
      }
    )
  elif base_filed and not output_filed:
    findings.append(_import_base_presence_finding(base, _vat_below_one_krona_text(rutor, base, _IMPORT_OUTPUT)))

  if output > _EPS and base + tolerance < expected:
    findings.append(
      {
        "code": "IMPORT_OUTPUT_WITHOUT_BASE",
        "status": "ERROR",
        "message": "Den utgående importmomsen (ruta 60-62) motsvarar ett "
        + f"beskattningsunderlag på cirka {_whole(expected)} kr, "
        + f"men ruta 50 innehåller bara {_whole(base)} kr: "
        + f"cirka {_whole(expected - base)} kr saknas. Skatteverket "
        + "kräver att importmoms kombineras med tullvärdesunderlag på "
        + "4545/4546/4547.",
        "rutor": [*_IMPORT],
      }
    )
  elif output_filed and not base_filed:
    findings.append(_import_output_presence_finding(output))
  return findings


def run_vat_declaration_checks(
  rutor: Mapping[str, Any], totals: Mapping[str, Mapping[str, Any]] | None = None, context: VatDeclarationCheckContext | None = None
) -> list[VatDeclarationCheck]:
  """runVatDeclarationChecks: the findings on a period's rutor, in a fixed order; none when the declaration is
  consistent. `totals` ({account: {debit, credit}}) sharpens RC_INPUT_VAT_MISMATCH, which without it reads ruta 48."""
  r = {ruta: to_double(amount) for ruta, amount in rutor.items()}
  facts = context or {}
  findings = [*_reverse_charge_findings(r, totals), *_sales_findings(r)]

  # Neither reaches a ruta, so no check above can see them.
  if revenue := facts.get("revenueAccountsWithoutRuta"):
    findings.append(revenue_account_without_ruta_finding(revenue))
  if moms := facts.get("vatAccountsWithoutRuta"):
    findings.append(vat_account_without_ruta_finding(moms))
  findings.extend(kontantmetod_cutoff_findings(facts.get("kontantmetodCutoff")))
  findings.extend(_import_findings(r))

  # FK009: the calculator and what is sent disagree.
  if abs(_sum(r, (*_SALES_OUTPUT, *_RC_OUTPUT, *_IMPORT_OUTPUT)) - r["ruta48"] - r["ruta49"]) > _EPS:
    findings.append(
      {
        "code": "SUMMA_MOMS_DRIFT",
        "status": "ERROR",
        "message": "Beräknad ruta 49 (moms att betala) stämmer inte överens med summan "
        + "av övriga rutor. Detta tyder på avrundningsfel i bokföringen. "
        + "Kontrollera huvudboken för perioden innan inlämning.",
        "rutor": ["ruta49"],
      }
    )
  return findings


def self_assessed_vat_without_any_input_vat(rutor: Mapping[str, Any]) -> bool:
  """selfAssessedVatWithoutAnyInputVat: beräknad utgående moms (rutor 30-32, 60-62) and no deductible input VAT at all.
  Never right with full avdragsrätt, so a review may not quiet the finding."""
  r = {ruta: to_double(rutor[ruta]) for ruta in (*_RC_OUTPUT, *_IMPORT_OUTPUT, "ruta48")}
  return _sum(r, (*_RC_OUTPUT, *_IMPORT_OUTPUT)) > _EPS and r["ruta48"] <= _EPS
