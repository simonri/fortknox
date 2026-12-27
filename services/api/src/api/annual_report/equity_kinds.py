"""The kinds of movement in the specification of changes in equity (K3 6.3 a-e), as stable keys with their printed labels
(src/lib/bokslut/arsredovisning/equity-kinds.ts). A module of its own so the request schemas can name the kinds without
loading the specification builder (and the ledger reads behind it)."""

from dataclasses import dataclass
from typing import Literal

# Stable keys. The group is the K3 6.3 letter the kind answers.
type EquityMovementKind = Literal[
  "arets_resultat",
  "rattelse_av_fel",
  "andrad_redovisningsprincip",
  "uppskrivning",
  "verkligt_varde",
  "ovriga_direkt_mot_eget_kapital",
  "utdelning",
  "aktieagartillskott",
  "aterbetalt_tillskott",
  "nyemission",
  "insatser_inbetalda",
  "insatser_aterbetalda",
  "andra_vardeoverforingar",
  "resultatdisposition",
  "fondemission",
  "omforing",
  "ovrigt",
]

type EquityFramework = Literal["k2", "k3"]


@dataclass(frozen=True)
class EquityMovementKindInfo:
  kind: EquityMovementKind
  # The row label in the årsredovisning (Swedish, statutory document text).
  label: str
  # K3 6.3: a = result, b = retroactive/error, c = direct to equity, d = owners, e = omföringar.
  group: Literal["a", "b", "c", "d", "e", "unclassified"]


# Kinds in presentation order (K3 6.3 a-e).
EQUITY_MOVEMENT_KINDS: tuple[EquityMovementKindInfo, ...] = (
  EquityMovementKindInfo("rattelse_av_fel", "Effekt av rättelse av fel", "b"),
  EquityMovementKindInfo("andrad_redovisningsprincip", "Effekt av ändrad redovisningsprincip", "b"),
  EquityMovementKindInfo("resultatdisposition", "Disposition enligt stämmans beslut", "e"),
  EquityMovementKindInfo("utdelning", "Utdelning", "d"),
  EquityMovementKindInfo("aktieagartillskott", "Erhållna tillskott", "d"),
  EquityMovementKindInfo("aterbetalt_tillskott", "Återbetalda tillskott", "d"),
  EquityMovementKindInfo("nyemission", "Nyemission", "d"),
  EquityMovementKindInfo("insatser_inbetalda", "Inbetalda insatser", "d"),
  EquityMovementKindInfo("insatser_aterbetalda", "Återbetalda insatser", "d"),
  EquityMovementKindInfo("andra_vardeoverforingar", "Andra värdeöverföringar till ägare", "d"),
  EquityMovementKindInfo("fondemission", "Fondemission", "e"),
  EquityMovementKindInfo("omforing", "Omföring mellan poster i eget kapital", "e"),
  EquityMovementKindInfo("uppskrivning", "Uppskrivning av anläggningstillgångar", "c"),
  EquityMovementKindInfo("verkligt_varde", "Förändring av verkligt värde", "c"),
  EquityMovementKindInfo("ovriga_direkt_mot_eget_kapital", "Övriga poster redovisade direkt mot eget kapital", "c"),
  EquityMovementKindInfo("ovrigt", "Övriga förändringar", "unclassified"),
  EquityMovementKindInfo("arets_resultat", "Årets resultat", "a"),
)

_LABELS = {info.kind: info.label for info in EQUITY_MOVEMENT_KINDS}

# The row labels of a K2 årsredovisning where the K2 taxonomy names the row differently (se-gen-base, "Förändringar i
# eget kapital"): the document prints the taxonomy's own rubrik, so nothing has to be logged as a changed rubrik in the
# iXBRL document (Bolagsverket's tillämpningsanvisning 2.20). A kind the K2 taxonomy has no row for keeps the general
# label.
_K2_LABELS: dict[EquityMovementKind, str] = {
  "resultatdisposition": "Balanseras i ny räkning",
  "utdelning": "Vinstutdelning",
  "aktieagartillskott": "Erhållna aktieägartillskott",
  "aterbetalt_tillskott": "Återbetalning av aktieägartillskott",
  "uppskrivning": "Uppskrivning av anläggningstillgång",
}


def equity_movement_label(kind: EquityMovementKind, framework: EquityFramework = "k3") -> str:
  """The row label of a kind, as the year's regelverk prints it (K3 when not said)."""
  return (_K2_LABELS.get(kind) if framework == "k2" else None) or _LABELS.get(kind, kind)


# Kinds the user may assign to a verifikat the ledger cannot classify.
USER_CLASSIFIABLE_KINDS: tuple[EquityMovementKind, ...] = (
  "rattelse_av_fel",
  "andrad_redovisningsprincip",
  "uppskrivning",
  "verkligt_varde",
  "ovriga_direkt_mot_eget_kapital",
  "utdelning",
  "aktieagartillskott",
  "aterbetalt_tillskott",
  "nyemission",
  "andra_vardeoverforingar",
  "omforing",
)
