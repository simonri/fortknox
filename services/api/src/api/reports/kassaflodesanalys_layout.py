"""The lines of the kassaflödesanalys (K3 chapter 7): key, order, label and K3 taxonomy concept (port of
src/lib/reports/kassaflodesanalys-layout.ts). The årsredovisning and the iXBRL mapping read the keys: add, never rename or
repurpose one."""

from typing import Literal, NamedTuple

type Section = Literal["lopande", "investering", "finansiering", "likvida_medel"]


class LayoutRow(NamedTuple):
  key: str
  section: Section
  kind: Literal["line", "subtotal", "total"]
  label: str
  concept: str | None
  """The concept of se-gen-base, indirekt metod; None where the taxonomy has none."""
  always_show: bool = False
  """Printed even when zero in both years."""


KASSAFLODESANALYS_LAYOUT: tuple[LayoutRow, ...] = (
  LayoutRow("rorelseresultat", "lopande", "line", "Rörelseresultat", "Rorelseresultat", always_show=True),
  LayoutRow(
    "justeringar_ej_kassaflode",
    "lopande",
    "line",
    "Justeringar för poster som inte ingår i kassaflödet",
    "JusteringPosterSomInteIngarIKassaflodet",
    always_show=True,
  ),
  LayoutRow("erhallen_utdelning", "lopande", "line", "Erhållen utdelning", "ErhallenUtdelning"),
  LayoutRow("erhallen_ranta", "lopande", "line", "Erhållen ränta", "ErhallenRanta"),
  LayoutRow("erlagd_ranta", "lopande", "line", "Erlagd ränta", "ErlagdRanta"),
  LayoutRow("ovriga_finansiella_poster", "lopande", "line", "Övriga finansiella poster", None),
  LayoutRow("betald_inkomstskatt", "lopande", "line", "Betald inkomstskatt", "BetaldSkatt", always_show=True),
  LayoutRow("koncernbidrag", "lopande", "line", "Erhållna och lämnade koncernbidrag", None),
  LayoutRow(
    "kassaflode_fore_rorelsekapital",
    "lopande",
    "subtotal",
    "Kassaflöde från den löpande verksamheten före förändringar av rörelsekapital",
    "KassaflodeLopandeVerksamhetenForeForandringarRorelsekapital",
    always_show=True,
  ),
  LayoutRow("forandring_varulager", "lopande", "line", "Förändring av varulager", "ForandringKassaflodeVarulagerPagaendeArbeten"),
  LayoutRow(
    "forandring_rorelsefordringar",
    "lopande",
    "line",
    "Förändring av rörelsefordringar",
    "ForandringKassaflodeRorelsefodringar",
    always_show=True,
  ),
  LayoutRow("forandring_rorelseskulder", "lopande", "line", "Förändring av rörelseskulder", "ForandringKassaflodeRorelseskulder", always_show=True),
  LayoutRow("ovriga_poster", "lopande", "line", "Övriga poster", None),
  LayoutRow("kassaflode_lopande", "lopande", "total", "Kassaflöde från den löpande verksamheten", "KassaflodeLopandeVerksamheten", always_show=True),
  LayoutRow(
    "investering_immateriella", "investering", "line", "Investeringar i immateriella anläggningstillgångar", "InvesteringImmateriellaAnlaggningstillgangar"
  ),
  LayoutRow(
    "forsaljning_immateriella", "investering", "line", "Försäljning av immateriella anläggningstillgångar", "ForsaljningImmateriellaAnlaggningstillgangar"
  ),
  LayoutRow(
    "investering_materiella",
    "investering",
    "line",
    "Investeringar i materiella anläggningstillgångar",
    "InvesteringMateriellaAnlaggningstillgangar",
  ),
  LayoutRow(
    "forsaljning_materiella",
    "investering",
    "line",
    "Försäljning av materiella anläggningstillgångar",
    "ForsaljningMateriellaAnlaggningstillgangar",
  ),
  LayoutRow(
    "investering_finansiella", "investering", "line", "Investeringar i finansiella anläggningstillgångar", "InvesteringFinansiellaAnlaggningstillgangar"
  ),
  LayoutRow(
    "forsaljning_finansiella",
    "investering",
    "line",
    "Försäljning och amortering av finansiella anläggningstillgångar",
    "ForsaljningFinansiellaAnlaggningstillgangar",
  ),
  LayoutRow(
    "forandring_kortfristiga_placeringar", "investering", "line", "Förändring av kortfristiga placeringar", "ForandringKassaflodeOvrigaKortfristigaPlaceringar"
  ),
  LayoutRow("forandring_sparrade_bankmedel", "investering", "line", "Förändring av spärrade bankmedel", None),
  LayoutRow(
    "kassaflode_investering", "investering", "total", "Kassaflöde från investeringsverksamheten", "KassaflodeInvesteringsverksamheten", always_show=True
  ),
  LayoutRow("upptagna_lan", "finansiering", "line", "Upptagna lån", "UpptagnaLan"),
  LayoutRow("amortering_lan", "finansiering", "line", "Amortering av lån", "AmorteringSkuld"),
  LayoutRow("forandring_checkrakningskredit", "finansiering", "line", "Förändring av checkräkningskredit", "ForandringCheckrakningskredit"),
  LayoutRow("nyemission", "finansiering", "line", "Nyemission", "NyemissionKassaflode"),
  LayoutRow("erhallna_aktieagartillskott", "finansiering", "line", "Erhållna aktieägartillskott", "ErhallnaAktieagartillskottKassaflode"),
  LayoutRow("utbetald_utdelning", "finansiering", "line", "Utbetald utdelning", "UtbetaldUtdelningKassaflode"),
  LayoutRow(
    "kassaflode_finansiering", "finansiering", "total", "Kassaflöde från finansieringsverksamheten", "KassaflodeFinansieringsverksamheten", always_show=True
  ),
  LayoutRow("arets_kassaflode", "likvida_medel", "total", "Årets kassaflöde", "AretsKassaflode", always_show=True),
  LayoutRow("likvida_medel_ib", "likvida_medel", "line", "Likvida medel vid årets början", "LikvidaMedel", always_show=True),
  LayoutRow("kursdifferens_likvida_medel", "likvida_medel", "line", "Kursdifferens i likvida medel", "LikvidaMedelKursdifferens"),
  LayoutRow("likvida_medel_ub", "likvida_medel", "total", "Likvida medel vid årets slut", "LikvidaMedel", always_show=True),
)
