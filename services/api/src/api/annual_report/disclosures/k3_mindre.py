"""The K3 (BFNAR 2012:1, consolidated 2025-12-15) disclosure requirements of a mindre aktiebolag
(src/lib/bokslut/arsredovisning/disclosures/k3-mindre.ts): förvaltningsberättelse, redovisningsprinciper and notes. Each entry
cites its source.

Entries that apply to större företag too carry both sizes; the större-only entries (ÅRL 5 kap. 25-48 §§, K3 3.12-3.13,
8.4-8.5, 2.2, ...) are a list of their own, added in disclosures/evaluation.py with `sizes=("larger",)`.
"""

from collections.abc import Callable, Sequence

from api.annual_report.disclosures.facts import DisclosureFacts
from api.annual_report.disclosures.types import (
  DisclosureAnswer,
  DisclosureApplicability,
  DisclosureChoice,
  DisclosureContext,
  DisclosureRequirement,
  Unsupported,
)
from api.closing.contract_revenue_methods import CONTRACT_REVENUE_METHOD_NAMES, contract_revenue_method_in_text
from api.common.zod import js_trim

type _Render = Callable[[DisclosureContext, DisclosureAnswer], str | None]


def _applies(ctx: DisclosureContext) -> DisclosureApplicability:
  return "applies"


def _ask(ctx: DisclosureContext) -> DisclosureApplicability:
  return "ask"


def _ask_public_company(ctx: DisclosureContext) -> DisclosureApplicability:
  """Only a publikt aktiebolag has shares traded on an MTF platform (ABL 1 kap. 7 §) or states related party transactions
  (ÅRL 5 kap. 23 §), so a private company is never asked."""
  return "ask" if ctx.facts.public_company is True else "not_applicable"


def _when(
  holds: Callable[[DisclosureFacts], bool], otherwise: DisclosureApplicability = "not_applicable"
) -> Callable[[DisclosureContext], DisclosureApplicability]:
  return lambda ctx: "applies" if holds(ctx.facts) else otherwise


def _hint(text: str, holds: Callable[[DisclosureFacts], bool] | None = None) -> Callable[[DisclosureContext], str | None]:
  return lambda ctx: text if holds is None or holds(ctx.facts) else None


def _text(answer: DisclosureAnswer) -> str | None:
  return js_trim(answer.get("text") or "") or None


def _typed_text(ctx: DisclosureContext, answer: DisclosureAnswer) -> str | None:
  return _text(answer)


def _nothing(ctx: DisclosureContext, answer: DisclosureAnswer) -> str | None:
  return None


def _fixed_text(text: str) -> _Render:
  return lambda ctx, answer: text


def _choice_text(label: str, choices: Sequence[DisclosureChoice], value: str | None) -> str | None:
  text = next((choice.text for choice in choices if choice.value == value), None)
  return f"{label}: {text}" if text else None


# The values are the register's ContractRevenueMethod. Answers stored under the earlier values ('alternativregeln',
# 'fardigstallandemetoden', whose label named the other method) match no choice and are asked again.
_CONTRACT_CHOICES = (
  DisclosureChoice("successiv", CONTRACT_REVENUE_METHOD_NAMES["successiv"], None),
  DisclosureChoice(
    "fardigstallande",
    CONTRACT_REVENUE_METHOD_NAMES["fardigstallande"],
    f"Pågående uppdrag till fast pris redovisas enligt {contract_revenue_method_in_text('fardigstallande')} (K3 punkt 23.31): intäkten redovisas när "
    + "uppdraget i allt väsentligt har slutförts. Uppdrag på löpande räkning intäktsredovisas i takt med att arbetet utförs.",
  ),
)

_INVENTORY_CHOICES = (
  DisclosureChoice(
    "fifo",
    "Lägsta värdets princip, först in först ut",
    "Varulagret värderas till det lägsta av anskaffningsvärdet och nettoförsäljningsvärdet. Anskaffningsvärdet beräknas enligt först in, först ut-principen.",
  ),
  DisclosureChoice(
    "vagt_genomsnitt",
    "Lägsta värdets princip, vägt genomsnitt",
    "Varulagret värderas till det lägsta av anskaffningsvärdet och nettoförsäljningsvärdet. Anskaffningsvärdet beräknas som ett vägt genomsnitt.",
  ),
  DisclosureChoice(
    "inkomstskattelagen",
    "Enligt inkomstskattelagen (K3 13.14)",
    "Varulagret värderas i juridisk person enligt bestämmelserna i inkomstskattelagen (K3 punkt 13.14).",
  ),
)

_DEVELOPMENT_CHOICES = (
  DisclosureChoice(
    "aktiveringsmodellen",
    "Aktiveringsmodellen",
    "Utgifter för internt upparbetade immateriella anläggningstillgångar redovisas enligt aktiveringsmodellen: utgifter i utvecklingsfasen som "
    + "uppfyller kriterierna i K3 kapitel 18 tas upp som tillgång, och ett motsvarande belopp förs från fritt eget kapital till fond för "
    + "utvecklingsutgifter.",
  ),
  DisclosureChoice(
    "kostnadsforingsmodellen",
    "Kostnadsföringsmodellen",
    "Utgifter för internt upparbetade immateriella anläggningstillgångar redovisas enligt kostnadsföringsmodellen: de kostnadsförs när de uppkommer.",
  ),
)


def _contracts_text(ctx: DisclosureContext, answer: DisclosureAnswer) -> str | None:
  if answer.get("choice") != "successiv":
    return _choice_text("Pågående uppdrag", _CONTRACT_CHOICES, answer.get("choice"))
  how = _text(answer)
  if not how:
    return None
  return f"Pågående uppdrag: Inkomster från uppdrag redovisas enligt {contract_revenue_method_in_text('successiv')}, i takt med färdigställandegraden. {how}"


K3_MINDRE_REQUIREMENTS: tuple[DisclosureRequirement, ...] = (
  # ── Förvaltningsberättelse
  DisclosureRequirement(
    id="fb.verksamhet",
    code="AR-MANAGEMENT-DESCRIPTION",
    title="Verksamheten",
    sources=(
      "ÅRL 6 kap. 1 § första stycket",
      "K3 3.7 a",
    ),
    placement="management_report",
    producer="typed",
    existing="Verksamhetsbeskrivning (description)",
    applicability=_applies,
    missing_message="Verksamhetsbeskrivning saknas.",
  ),
  DisclosureRequirement(
    id="fb.vasentliga_handelser",
    code="AR-MANAGEMENT-EVENTS",
    title="Väsentliga händelser under räkenskapsåret",
    sources=(
      "ÅRL 6 kap. 1 § andra stycket 1-2",
      "K3 3.7 b",
    ),
    placement="management_report",
    producer="typed",
    existing="Väsentliga händelser (important_events)",
    applicability=_applies,
    missing_message="Uppgift om väsentliga händelser saknas.",
  ),
  DisclosureRequirement(
    id="fb.externa_faktorer",
    code="AR-K3-FB-EXTERNAL-FACTORS",
    title="Viktiga externa faktorer",
    concept="ViktigaExternaFaktorerPaverkatForetagetStallningResultat",
    sources=(
      "ÅRL 6 kap. 1 § andra stycket 1",
      "K3 3.7 c",
    ),
    placement="management_report",
    producer="typed",
    question=(
      "Har viktiga externa faktorer, till exempel marknaden, råvaruförsörjningen, räntor eller valutakurser, påverkat företagets ställning och resultat "
      + "under året?"
    ),
    text_label="Beskriv faktorerna och hur de har påverkat företaget.",
    applicability=_ask,
    render=_typed_text,
    missing_message="Ange om viktiga externa faktorer har påverkat företagets ställning och resultat (K3 3.7 c).",
  ),
  DisclosureRequirement(
    id="fb.speciella_omstandigheter",
    code="AR-K3-FB-SPECIAL-CIRCUMSTANCES",
    title="Speciella omständigheter",
    concept="SpeciellaOmstandigheterBerorForetaget",
    sources=(
      "ÅRL 6 kap. 1 § andra stycket 1",
      "K3 3.7 d",
    ),
    placement="management_report",
    producer="typed",
    question=(
      "Finns det speciella omständigheter som i särskild grad berör företaget, till exempel leasing av anläggningstillgångar, offentliga bidrag, "
      + "fordringar och skulder i utländsk valuta eller rättelse av fel?"
    ),
    text_label="Beskriv omständigheterna.",
    applicability=_when(lambda f: "rattelse_av_fel" in f.equity_kinds, otherwise="ask"),
    hint=_hint("Eget kapital har rättats för ett fel under året: det ska nämnas här (K3 3.7 kommentar).", lambda f: "rattelse_av_fel" in f.equity_kinds),
    render=_typed_text,
    missing_message="Ange om speciella omständigheter i särskild grad berör företaget (K3 3.7 d).",
  ),
  DisclosureRequirement(
    id="fb.agare",
    code="AR-K3-FB-MAJOR-OWNERS",
    title="Ägarförhållanden",
    concept="UppgiftAgareMerAnTioProcentAndelarRoster",
    sources=("K3 3.7 e",),
    placement="management_report",
    producer="typed",
    question="Finns det ägare som har mer än tio procent av antalet andelar eller rösterna i företaget?",
    text_label="Ange ägarna och deras andel av kapital och röster.",
    applicability=_ask,
    render=_typed_text,
    missing_message="Ange om någon ägare har mer än tio procent av andelarna eller rösterna (K3 3.7 e).",
  ),
  DisclosureRequirement(
    id="fb.agarstruktur",
    code="AR-K3-FB-OWNERSHIP-CHANGES",
    title="Förändringar i ägarstrukturen",
    concept="VasentligaAndringarAgarstrukturen",
    sources=("K3 3.7 g",),
    placement="management_report",
    producer="typed",
    question="Har det skett väsentliga förändringar i ägarstrukturen under året?",
    text_label="Beskriv förändringarna.",
    applicability=_ask,
    render=_typed_text,
    missing_message="Ange om ägarstrukturen har förändrats väsentligt (K3 3.7 g).",
  ),
  DisclosureRequirement(
    id="fb.flerarsoversikt",
    code="AR-K3-FB-MULTI-YEAR",
    title="Flerårsöversikt",
    sources=(
      "ÅRL 6 kap. 1 § första stycket",
      "K3 3.5A",
    ),
    placement="management_report",
    producer="generated",
    existing="Flerårsöversikt ur bokföringen (nettoomsättning, resultat efter finansiella poster, soliditet)",
    applicability=_applies,
    missing_message="Flerårsöversikten saknas.",
  ),
  DisclosureRequirement(
    id="fb.fortlevnad",
    code="AR-K3-GOING-CONCERN",
    title="Fortlevnad",
    concept="ForetagetTillamparInteFortlevnadsprincipen",
    sources=(
      "ÅRL 2 kap. 4 § första stycket 1",
      "ÅRL 5 kap. 5 §",
      "K3 3.8",
    ),
    placement="management_report",
    producer="typed",
    question="Kan företaget fortsätta att tillämpa fortlevnadsprincipen, det vill säga driva verksamheten vidare minst tolv månader efter balansdagen?",
    choices=(
      DisclosureChoice("tillampas", "Ja, fortlevnadsprincipen tillämpas", ""),
      DisclosureChoice("tillampas_inte", "Nej, verksamheten kan inte fortsätta", ""),
    ),
    applicability=_applies,
    unsupported=Unsupported(
      "AR-K3-GOING-CONCERN-UNSUPPORTED",
      "Företaget kan inte längre tillämpa fortlevnadsprincipen. Fortknox K3-dokument stöder inte en årsredovisning som upprättas utan "
      + "fortlevnadsprincipen (ÅRL 5 kap. 5 §, K3 3.8): upprätta den med redovisningskonsult eller revisor.",
      lambda ctx, answer: answer.get("choice") == "tillampas_inte",
    ),
    render=_nothing,
    missing_message="Ange om fortlevnadsprincipen tillämpas (K3 3.8).",
  ),
  DisclosureRequirement(
    id="fb.kontrollbalans",
    code="AR-K3-FB-KONTROLLBALANS",
    title="Kontrollbalansräkning",
    concept="Kontrollbalansrakning",
    sources=(
      "ABL 25 kap. 13 §",
      "K3 3.11",
    ),
    placement="management_report",
    producer="typed",
    text_label="Ange att en kontrollbalansräkning har upprättats eller ska upprättas, och när den upprättades eller ska upprättas.",
    applicability=_when(lambda f: f.equity_below_half_share_capital),
    hint=_hint("Eget kapital understiger hälften av det registrerade aktiekapitalet."),
    render=_typed_text,
    missing_message=(
      "Eget kapital understiger hälften av aktiekapitalet: förvaltningsberättelsen ska ange att en kontrollbalansräkning har upprättats eller ska "
      + "upprättas (K3 3.11)."
    ),
  ),
  DisclosureRequirement(
    id="fb.egna_aktier",
    code="AR-K3-FB-OWN-SHARES",
    title="Egna aktier",
    concept="EgnaAktier",
    sources=("ÅRL 6 kap. 1 § andra stycket 6-9",),
    placement="management_report",
    producer="typed",
    text_label=(
      "Ange antal och kvotvärde för de egna aktier som innehas och som förvärvats eller överlåtits under året, deras andel av aktiekapitalet, "
      + "ersättningen och skälen för förvärven eller överlåtelserna."
    ),
    applicability=_when(lambda f: f.own_shares),
    render=_typed_text,
    missing_message="Företaget har egna aktier: förvaltningsberättelsen ska lämna upplysningarna i ÅRL 6 kap. 1 § andra stycket 6-9.",
  ),
  DisclosureRequirement(
    id="fb.eget_kapital",
    code="AR-K3-EQUITY-UNCLASSIFIED",
    title="Förändring av eget kapital",
    sources=(
      "ÅRL 6 kap. 2 § andra stycket",
      "K3 6.3 a-e",
      "K3 3.10",
    ),
    placement="management_report",
    producer="generated",
    existing="Specifikationen av förändringar i eget kapital ur bokföringen (equity-specification.ts)",
    applicability=_applies,
    unsupported=Unsupported(
      "AR-K3-EQUITY-UNCLASSIFIED",
      "Ett eller flera verifikat ändrar eget kapital mot konton som inte visar vad förändringen är. Ange för varje verifikat om det är en rättelse av "
      + "fel, en ändrad redovisningsprincip, en transaktion med ägarna eller något annat (K3 6.3).",
      lambda ctx, answer: bool(ctx.facts.equity_unclassified),
    ),
    missing_message="Specifikationen av förändringar i eget kapital saknas.",
  ),
  DisclosureRequirement(
    id="fb.resultatdisposition",
    code="AR-MANAGEMENT-DISPOSITION",
    title="Förslag till resultatdisposition",
    sources=(
      "ÅRL 6 kap. 2 § första stycket",
      "K3 3.14",
    ),
    placement="management_report",
    producer="typed",
    existing="Förslag till resultatdisposition (resultatdisposition, proposed_dividend)",
    applicability=_applies,
    missing_message="Styrelsens förslag till resultatdisposition saknas.",
  ),
  # ── Redovisnings- och värderingsprinciper (not 1)
  DisclosureRequirement(
    id="pr.ramverk",
    code="AR-K3-PRINCIPLES-FRAMEWORK",
    title="Tillämpat regelverk",
    sources=(
      "ÅRL 5 kap. 4 §",
      "K3 1.6",
      "K3 8.3 första stycket",
    ),
    placement="principles",
    producer="generated",
    existing="Första stycket i not 1 (buildK3RedovisningsPrinciper)",
    applicability=_applies,
    missing_message="Not 1 anger inte regelverket.",
  ),
  DisclosureRequirement(
    id="pr.intakter_uppdrag",
    code="AR-K3-PRINCIPLES-CONTRACTS",
    title="Pågående uppdrag",
    sources=(
      "K3 23.29 b",
      "K3 23.31",
    ),
    placement="principles",
    producer="typed",
    question="Hur redovisas pågående uppdrag (pågående arbete för annans räkning)?",
    text_label="Beskriv hur färdigställandegraden fastställs.",
    choices=_CONTRACT_CHOICES,
    applicability=_when(lambda f: f.contracts_in_progress != 0),
    hint=_hint("Balansräkningen har pågående arbete för annans räkning."),
    render=_contracts_text,
    missing_message="Ange hur pågående uppdrag redovisas och hur färdigställandegraden fastställs (K3 23.29 b).",
  ),
  DisclosureRequirement(
    id="pr.varulager",
    code="AR-K3-PRINCIPLES-INVENTORY",
    title="Varulager",
    sources=(
      "ÅRL 4 kap. 9 §",
      "K3 13",
      "K3 13.14",
      "K3 8.3 andra stycket",
    ),
    placement="principles",
    producer="typed",
    question="Hur värderas varulagret?",
    choices=_INVENTORY_CHOICES,
    applicability=_when(lambda f: f.inventory != 0),
    render=lambda ctx, answer: _choice_text("Varulager", _INVENTORY_CHOICES, answer.get("choice")),
    missing_message="Ange hur varulagret värderas (K3 kapitel 13).",
  ),
  DisclosureRequirement(
    id="pr.utveckling",
    code="AR-K3-PRINCIPLES-DEVELOPMENT",
    title="Internt upparbetade immateriella tillgångar",
    sources=(
      "K3 18.7",
      "K3 18.28 kommentar",
      "ÅRL 4 kap. 2 §",
    ),
    placement="principles",
    producer="typed",
    question="Har företaget utgifter för internt upparbetade immateriella anläggningstillgångar, till exempel egen utveckling av programvara?",
    choices=_DEVELOPMENT_CHOICES,
    applicability=_when(lambda f: bool(f.development_model) or f.capitalized_development != 0, otherwise="ask"),
    satisfied_by_facts=lambda ctx: bool(ctx.facts.development_model),
    hint=_hint("Balansräkningen har balanserade utgifter för utvecklingsarbeten (konto 1010-1019).", lambda f: f.capitalized_development != 0),
    render=lambda ctx, answer: _choice_text("Immateriella tillgångar", _DEVELOPMENT_CHOICES, ctx.facts.development_model or answer.get("choice")),
    missing_message="Ange om aktiveringsmodellen eller kostnadsföringsmodellen tillämpas för internt upparbetade immateriella tillgångar (K3 18.28 kommentar).",
  ),
  DisclosureRequirement(
    id="pr.goodwill",
    code="AR-K3-PRINCIPLES-GOODWILL",
    title="Goodwill",
    sources=(
      "ÅRL 5 kap. 9 §",
      "K3 18.20",
    ),
    placement="principles",
    producer="typed",
    text_label="Ange avskrivningsperioden för goodwill och skälen för den.",
    applicability=_when(lambda f: f.goodwill != 0),
    render=lambda ctx, answer: f"Goodwill: {written}" if (written := _text(answer)) else None,
    missing_message="Företaget redovisar goodwill: ange avskrivningsperioden och skälen för den (ÅRL 5 kap. 9 §).",
  ),
  DisclosureRequirement(
    id="pr.bidrag",
    code="AR-K3-PRINCIPLES-GRANTS",
    title="Offentliga bidrag",
    sources=(
      "K3 24.5",
      "K3 24.8",
    ),
    placement="principles",
    producer="generated",
    question="Har anläggningstillgångar anskaffats med offentliga bidrag?",
    applicability=_ask,
    render=_fixed_text(
      "Offentliga bidrag: Offentliga bidrag som avser förvärv av anläggningstillgångar har minskat tillgångarnas anskaffningsvärde. Anskaffningsvärdet "
      + "i noten om anläggningstillgångar avser det redovisade anskaffningsvärdet (K3 punkt 24.8)."
    ),
    missing_message="Ange om anläggningstillgångar har anskaffats med offentliga bidrag (K3 24.8).",
  ),
  DisclosureRequirement(
    id="pr.valuta",
    code="AR-K3-PRINCIPLES-FX",
    title="Fordringar och skulder i utländsk valuta",
    sources=(
      "K3 8.3A",
      "K3 30.3",
      "K3 30.7",
    ),
    placement="principles",
    producer="confirmed",
    question="Har företaget tillgångar, avsättningar eller skulder i annan valuta än svenska kronor på balansdagen?",
    confirmation="Monetära poster i utländsk valuta är omräknade till balansdagens kurs i bokföringen (K3 punkt 30.3).",
    applicability=_ask,
    render=_fixed_text(
      "Utländsk valuta: Monetära poster i utländsk valuta räknas om till balansdagens kurs. Kursdifferenser på rörelsefordringar och rörelseskulder "
      + "redovisas i rörelseresultatet och övriga kursdifferenser bland finansiella poster."
    ),
    missing_message="Ange om företaget har poster i utländsk valuta och hur de räknats om (K3 8.3A).",
  ),
  DisclosureRequirement(
    id="pr.anlaggningar",
    code="AR-K3-PRINCIPLES-DEPRECIATION",
    title="Avskrivningsmetod och nyttjandeperioder",
    sources=(
      "ÅRL 5 kap. 8 § andra stycket",
      "K3 17.23",
      "K3 18.28",
    ),
    placement="principles",
    producer="generated",
    existing="Not 1 (linjär avskrivning) och noten Materiella anläggningstillgångar (nyttjandeperioder ur anläggningsregistret)",
    applicability=_applies,
    missing_message="Avskrivningsmetod och nyttjandeperioder saknas.",
  ),
  DisclosureRequirement(
    id="pr.ovriga_principer",
    code="AR-K3-PRINCIPLES-OTHER",
    title="Intäkter, leasing, skatter och finansiella instrument",
    sources=(
      "K3 8.3 andra stycket",
      "K3 23.29 a",
      "K3 20.29",
      "K3 29.37",
      "K3 kapitel 11",
    ),
    placement="principles",
    producer="generated",
    existing="Not 1 (buildK3RedovisningsPrinciper: intäkter, leasing enligt 20.29, uppskjuten skatt, finansiella instrument)",
    applicability=_applies,
    missing_message="Redovisningsprinciperna saknas.",
  ),
  # ── Noter
  DisclosureRequirement(
    id="not.avvikelser",
    code="AR-K3-NOTE-DEPARTURES",
    title="Avvikelser från redovisningsprinciper",
    sources=(
      "ÅRL 2 kap. 3 § tredje stycket",
      "ÅRL 2 kap. 4 § andra stycket",
      "ÅRL 5 kap. 5 §",
    ),
    placement="note",
    producer="typed",
    question="Har företaget avvikit från en grundläggande redovisningsprincip (ÅRL 2 kap. 4 §) eller från en bestämmelse för att ge en rättvisande bild?",
    text_label="Ange skälen för avvikelsen och en bedömning av effekten på ställning och resultat.",
    applicability=_ask,
    render=_typed_text,
    missing_message="Ange om företaget har avvikit från en grundläggande redovisningsprincip (ÅRL 5 kap. 5 §).",
  ),
  DisclosureRequirement(
    id="not.principbyte",
    code="AR-K3-NOTE-POLICY-CHANGE",
    title="Byte av redovisningsprincip",
    sources=(
      "K3 10.6",
      "K3 10.7",
      "ÅRL 3 kap. 5 §",
      "ÅRL 5 kap. 7 §",
    ),
    placement="note",
    producer="typed",
    question="Har företaget bytt redovisningsprincip under året?",
    text_label=(
      "Beskriv bytet, justeringsbeloppen för varje påverkad post (eller varför de inte kan beräknas), varför den nya principen ger mer tillförlitlig och "
      + "relevant information vid ett frivilligt byte, och den bristande jämförbarheten om jämförelsetalen inte räknats om."
    ),
    applicability=_when(lambda f: "andrad_redovisningsprincip" in f.equity_kinds, otherwise="ask"),
    hint=_hint("Eget kapital har justerats för en ändrad redovisningsprincip under året.", lambda f: "andrad_redovisningsprincip" in f.equity_kinds),
    render=_typed_text,
    missing_message="Ange om företaget har bytt redovisningsprincip (K3 10.6-10.7).",
  ),
  DisclosureRequirement(
    id="not.rattelse",
    code="AR-K3-NOTE-ERROR-CORRECTION",
    title="Rättelse av fel",
    sources=(
      "K3 10.12 tredje stycket",
      "K3 10.14",
    ),
    placement="note",
    producer="typed",
    question="Har företaget rättat ett väsentligt fel från ett tidigare år genom att räkna om ingående balans för detta räkenskapsår?",
    text_label="Beskriv felet och vilken effekt rättelsen har på resultat och ställning (den bristande jämförbarheten).",
    applicability=_when(lambda f: "rattelse_av_fel" in f.equity_kinds, otherwise="ask"),
    hint=_hint("Eget kapital har rättats för ett fel under året.", lambda f: "rattelse_av_fel" in f.equity_kinds),
    render=_typed_text,
    missing_message="Ange om ett väsentligt fel har rättats mot ingående eget kapital (K3 10.14).",
  ),
  DisclosureRequirement(
    id="not.jamforelsetal",
    code="AR-K3-NOTE-COMPARABILITY",
    title="Jämförelsetal",
    sources=(
      "ÅRL 3 kap. 5 § tredje stycket",
      "ÅRL 5 kap. 7 §",
      "K3 3.5",
    ),
    placement="note",
    producer="typed",
    question="Finns det en post vars belopp inte är jämförbart med föregående års, eller där föregående års belopp har anpassats?",
    text_label="Ange posten, varför beloppen inte är jämförbara eller hur jämförelsebeloppet har anpassats.",
    applicability=_ask,
    render=_typed_text,
    missing_message="Ange om något jämförelsebelopp inte är jämförbart eller har anpassats (ÅRL 5 kap. 7 §).",
  ),
  DisclosureRequirement(
    id="not.exceptionella_poster",
    code="AR-K3-NOTE-EXCEPTIONAL",
    title="Exceptionella intäkter och kostnader",
    sources=("ÅRL 5 kap. 19 §",),
    placement="note",
    producer="typed",
    question=(
      "Har företaget haft intäkter eller kostnader som är exceptionella i fråga om storlek eller förekomst, till exempel stora nedskrivningar, en "
      + "omstrukturering eller en uppgörelse i en rättstvist?"
    ),
    text_label="Ange arten och storleken av varje sådan intäkt eller kostnad.",
    applicability=_ask,
    render=_typed_text,
    missing_message="Ange om företaget har haft exceptionella intäkter eller kostnader (ÅRL 5 kap. 19 §).",
  ),
  DisclosureRequirement(
    id="not.arrangemang",
    code="AR-K3-NOTE-OFF-BALANCE",
    title="Ekonomiska arrangemang som inte redovisas i balansräkningen",
    sources=("ÅRL 5 kap. 17 §",),
    placement="note",
    producer="typed",
    question="Har företaget ekonomiska arrangemang som inte redovisas i balansräkningen men är förenade med betydande risker eller fördelar för företaget?",
    text_label="Ange arrangemangens inriktning och kommersiella syfte.",
    applicability=_ask,
    render=_typed_text,
    missing_message="Ange om företaget har ekonomiska arrangemang utanför balansräkningen (ÅRL 5 kap. 17 §).",
  ),
  DisclosureRequirement(
    id="not.lan_ledande",
    code="AR-K3-NOTE-MANAGEMENT-LOANS",
    title="Lån till ledande befattningshavare",
    sources=("ÅRL 5 kap. 18 §",),
    placement="note",
    producer="typed",
    question="Har företaget lämnat lån till, eller ställt säkerhet, garanti eller annat åtagande för, en styrelseledamot, styrelsesuppleant, VD eller vice VD?",
    text_label=(
      "Ange lånens storlek, huvudsakliga villkor, räntesatser, återbetalda belopp, säkerheter och åtaganden, befattningshavarens anknytning till "
      + "företaget och lån som skrivits av."
    ),
    applicability=_ask,
    hint=_hint("Balansräkningen har lån till delägare eller närstående (konto 1360-1369 eller 1685).", lambda f: f.shareholder_loans != 0),
    render=_typed_text,
    missing_message="Ange om företaget har lån till eller åtaganden för styrelseledamöter eller VD (ÅRL 5 kap. 18 §).",
  ),
  DisclosureRequirement(
    id="not.koncernataganden",
    code="AR-K3-NOTE-GROUP-COMMITMENTS",
    title="Åtaganden till förmån för koncernföretag m.fl.",
    sources=("ÅRL 5 kap. 16 §",),
    placement="note",
    producer="typed",
    question=(
      "Har företaget ställda säkerheter, garantier eller ekonomiska åtaganden till förmån för ett koncernföretag, ett intresseföretag eller ett "
      + "gemensamt styrt företag?"
    ),
    text_label="Ange åtagandena och till förmån för vilket företag.",
    applicability=_ask,
    render=_typed_text,
    missing_message="Ange om företaget har åtaganden till förmån för koncernföretag eller intresseföretag (ÅRL 5 kap. 16 §).",
  ),
  DisclosureRequirement(
    id="not.eventualforpliktelser_k3",
    code="AR-K3-NOTE-CONTINGENT",
    title="Eventualförpliktelser",
    sources=(
      "ÅRL 5 kap. 15 §",
      "K3 21.16A",
      "K3 21.17A",
    ),
    placement="note",
    producer="confirmed",
    confirmation=(
      "Eventualförpliktelserna anges till en uppskattning av deras finansiella effekt värderad enligt K3 punkt 21.9-21.13, och borgensåtaganden och "
      + "ansvar som obegränsat ansvarig delägare är medtagna även när sannolikheten för reglering är ytterst liten (K3 punkt 21.16A och 21.17A)."
    ),
    applicability=_applies,
    missing_message="Bekräfta att eventualförpliktelserna är värderade enligt K3 21.16A och att borgensåtaganden alltid är medtagna (K3 21.17A).",
  ),
  DisclosureRequirement(
    id="not.stallda_sakerheter_k3",
    code="AR-K3-NOTE-SECURITIES",
    title="Ställda säkerheter",
    sources=(
      "ÅRL 5 kap. 14 §",
      "K3 8.6A",
    ),
    placement="note",
    producer="confirmed",
    confirmation="Ställda säkerheter anges med redovisat värde för panter och nominellt belopp för inteckningar (K3 punkt 8.6A).",
    applicability=_applies,
    missing_message="Bekräfta att ställda säkerheter anges enligt K3 8.6A.",
  ),
  DisclosureRequirement(
    id="not.handelser_efter_balansdagen",
    code="AR-K3-NOTE-EVENTS-AFTER",
    title="Väsentliga händelser efter balansdagen",
    concept="NotVasentligaHandelserRakenskapsaretsSlut",
    sources=(
      "ÅRL 5 kap. 22 §",
      "K3 32.4",
    ),
    placement="note",
    producer="typed",
    question="Har det inträffat händelser av väsentlig betydelse för företaget efter räkenskapsårets slut?",
    text_label="Ange händelsernas art och ekonomiska effekt, eller att effekten inte kan uppskattas (K3 32.4).",
    applicability=_ask,
    render=_typed_text,
    render_none="Inga väsentliga händelser har inträffat efter räkenskapsårets slut.",
    missing_message="Ange om väsentliga händelser har inträffat efter räkenskapsårets slut (ÅRL 5 kap. 22 §).",
  ),
  DisclosureRequirement(
    id="not.uppskrivningsfond",
    code="AR-K3-NOTE-REVALUATION-RESERVE",
    title="Uppskrivningsfond",
    sources=(
      "ÅRL 5 kap. 11 §",
      "K3 6.3 kommentar",
    ),
    placement="note",
    producer="typed",
    text_label=(
      "Ange hur avsättningarna till fonden har behandlats skattemässigt, hur belopp som förts från fonden har använts, och det värde som skulle ha "
      + "redovisats om tillgångarna inte hade skrivits upp."
    ),
    applicability=_when(lambda f: f.revaluation_reserve_changed),
    render=_typed_text,
    missing_message="Uppskrivningsfonden har ändrats: noten ska lämna sammanställningen i ÅRL 5 kap. 11 §.",
  ),
  DisclosureRequirement(
    id="not.verkligt_varde",
    code="AR-K3-NOTE-FAIR-VALUE",
    title="Finansiella instrument värderade till verkligt värde",
    sources=(
      "ÅRL 4 kap. 14 a-e §§",
      "ÅRL 5 kap. 10 och 12 §§",
      "K3 kapitel 12",
    ),
    placement="note",
    producer="typed",
    question="Värderar företaget finansiella instrument till verkligt värde enligt ÅRL 4 kap. 14 a § (K3 kapitel 12)?",
    applicability=_when(lambda f: f.fair_value_reserve, otherwise="ask"),
    unsupported=Unsupported(
      "AR-K3-FAIR-VALUE-UNSUPPORTED",
      "Fortknox K3-dokument stöder ännu inte värdering till verkligt värde (K3 kapitel 12, ÅRL 5 kap. 10 och 12 §§): upprätta årsredovisningen med "
      + "redovisningskonsult eller revisor.",
      lambda ctx, answer: ctx.facts.fair_value_reserve or answer.get("applies") is True,
    ),
    render=_nothing,
    missing_message="Ange om finansiella instrument värderas till verkligt värde (ÅRL 4 kap. 14 a §).",
  ),
  DisclosureRequirement(
    id="not.narstaende_publikt",
    code="AR-K3-NOTE-RELATED-PARTIES",
    title="Transaktioner med närstående",
    sources=(
      "ÅRL 5 kap. 23 § andra stycket",
      "ÅRL 5 kap. 24 §",
    ),
    sizes=("smaller",),
    placement="note",
    producer="typed",
    question="Har bolaget genomfört transaktioner på andra än marknadsmässiga villkor med någon som har ett betydande aktieinnehav eller är styrelseledamot?",
    text_label="Ange transaktionernas art och belopp, närståendeförhållandet och övriga uppgifter som behövs för att bedöma ställningen.",
    applicability=_ask_public_company,
    render=_typed_text,
    missing_message="Ett publikt aktiebolag ska ange transaktioner med närstående på andra än marknadsmässiga villkor (ÅRL 5 kap. 23 §).",
  ),
  DisclosureRequirement(
    id="not.finansiella_anlaggningstillgangar",
    code="AR-K3-NOTE-FINANCIAL-FIXED-ASSETS",
    title="Finansiella anläggningstillgångar",
    sources=("ÅRL 5 kap. 8 §",),
    placement="note",
    producer="generated",
    existing="Noten Finansiella anläggningstillgångar ur bokföringen (ledger-fixed-asset-notes.ts)",
    applicability=_when(lambda f: f.financial_fixed_assets),
    missing_message="Noten om finansiella anläggningstillgångar saknas.",
  ),
  DisclosureRequirement(
    id="not.anlaggningstillgangar",
    code="AR-K3-NOTE-FIXED-ASSETS",
    title="Immateriella och materiella anläggningstillgångar",
    sources=(
      "ÅRL 5 kap. 8 §",
      "K3 17.23",
      "K3 18.28",
    ),
    placement="note",
    producer="generated",
    applicability=_when(lambda f: f.fixed_assets_in_ledger),
    satisfied_by_facts=lambda ctx: ctx.facts.fixed_asset_note_from_register,
    missing_message=(
      "Bokföringen har immateriella eller materiella anläggningstillgångar men anläggningsregistret saknar dem, så noten om anläggningstillgångar (ÅRL 5 "
      + "kap. 8 §) kan inte tas fram. Lägg in tillgångarna i anläggningsregistret."
    ),
  ),
  DisclosureRequirement(
    id="not.medelantal",
    code="AR-K3-NOTE-EMPLOYEES",
    title="Medelantal anställda",
    sources=(
      "ÅRL 5 kap. 20 §",
      "K3 8.6B",
    ),
    placement="note",
    producer="generated",
    existing="Noten Medelantal anställda (Löner eller angivet antal)",
    applicability=_applies,
    missing_message="Noten om medelantal anställda saknas.",
  ),
  DisclosureRequirement(
    id="not.langfristiga_skulder",
    code="AR-NOTE-LONG-DEBT-UNCONFIRMED",
    title="Långfristiga skulder",
    sources=("ÅRL 5 kap. 13 §",),
    placement="note",
    producer="confirmed",
    existing="Lagstadgade upplysningar: långfristiga skulder (med bekräftelse)",
    applicability=_applies,
    missing_message="Uppgiften om långfristiga skulder är inte bekräftad.",
  ),
  DisclosureRequirement(
    id="not.moderforetag",
    code="AR-NOTE-PARENT-UNCONFIRMED",
    title="Moderföretag",
    sources=("ÅRL 5 kap. 21 §",),
    placement="note",
    producer="confirmed",
    existing="Lagstadgade upplysningar: koncernförhållanden (med bekräftelse)",
    applicability=_applies,
    missing_message="Uppgiften om moderföretag är inte bekräftad.",
  ),
  # A new company's first financial report is its first K3 year (K3
  # 35.3): nothing to restate, no relief rule applied, no principle
  # changed, so the note is generated. A first K3 year after K2 is
  # blocked in eligibility.ts (AR-K3-FIRST-YEAR-UNSUPPORTED) and an
  # unknown history there too (AR-K3-FIRST-YEAR-UNKNOWN).
  DisclosureRequirement(
    id="not.forsta_k3_aret",
    code="AR-K3-NOTE-FIRST-YEAR",
    title="Första gången K3 tillämpas",
    sources=(
      "K3 35.3",
      "K3 35.31",
      "K3 35.33",
      "BFNAR 2012:4 punkt 3",
    ),
    placement="note",
    producer="generated",
    applicability=lambda ctx: "applies" if ctx.first_year == "new_company" else "not_applicable",
    render=_fixed_text(
      "Detta är företagets första årsredovisning och första gången Bokföringsnämndens allmänna råd BFNAR 2012:1 Årsredovisning och koncernredovisning "
      + "(K3) tillämpas. Inga lättnadsregler enligt punkterna 35.21-35.30 har tillämpats och inga redovisningsprinciper har ändrats vid övergången, "
      + "eftersom det inte finns någon tidigare finansiell rapport."
    ),
    missing_message="Upplysningen om att K3 tillämpas för första gången saknas (K3 35.31).",
  ),
  DisclosureRequirement(
    id="not.mtf_prospekt",
    code="AR-K3-NOTE-MTF-PROSPECTUS",
    title="Nya uppgifter enligt prospekt eller upptagandedokument",
    sources=("ÅRL 5 kap. 18 a § (i kraft 2026-12-05)",),
    placement="note",
    producer="typed",
    question=(
      "Handlas bolagets aktier på en MTF-plattform efter att bolaget lämnat uppgifter i ett prospekt eller ett upptagandedokument, och finns det nya "
      + "sådana uppgifter att lämna?"
    ),
    text_label="Ange de nya uppgifterna.",
    applicability=_ask_public_company,
    render=_typed_text,
    missing_message="Ange om bolaget har nya uppgifter att lämna enligt ÅRL 5 kap. 18 a § (aktier på en MTF-plattform).",
  ),
)
