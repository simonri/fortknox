"""The momsdeklaration as Skatteverket's momsuppgift payload (src/extensions/general/skatteverket/lib/mappers.ts)."""

from collections.abc import Mapping
from typing import Any, Final

from api.reports import service as reports_service

MOMSUPPGIFT_FIELD_BY_RUTA: Final[dict[str, str]] = {
  # Taxable sales basis
  "ruta05": "momspliktigForsaljning",
  "ruta06": "momspliktigaUttag",
  "ruta07": "vinstmarginal",
  "ruta08": "hyresInkomst",
  # Output VAT on sales
  "ruta10": "momsForsaljningUtgaendeHog",
  "ruta11": "momsForsaljningUtgaendeMedel",
  "ruta12": "momsForsaljningUtgaendeLag",
  # Reverse charge purchase bases
  "ruta20": "inkopVarorEU",
  "ruta21": "inkopTjansterEU",
  "ruta22": "inkopTjansterUtanforEU",
  "ruta23": "inkopVarorSE",
  "ruta24": "inkopTjansterSE",
  # Output VAT on reverse charge purchases
  "ruta30": "momsInkopUtgaendeHog",
  "ruta31": "momsInkopUtgaendeMedel",
  "ruta32": "momsInkopUtgaendeLag",
  # EU/export sales
  "ruta35": "forsaljningVarorEU",
  "ruta36": "forsaljningVarorUtanforEU",
  "ruta37": "inkopVaror3pHandel",
  "ruta38": "forsaljningVaror3pHandel",
  "ruta39": "forsaljningTjansterEU",
  "ruta40": "ovrigForsaljningTjansterUtanforSE",
  "ruta41": "forsaljningBskKopareSE",
  "ruta42": "momsfriForsaljning",
  # Input VAT
  "ruta48": "ingaendeMomsAvdrag",
  # Net VAT
  "ruta49": "summaMoms",
  # Import
  "ruta50": "import",
  "ruta60": "momsImportUtgaendeHog",
  "ruta61": "momsImportUtgaendeMedel",
  "ruta62": "momsImportUtgaendeLag",
}
"""Every ruta of the declaration and the momsuppgift field that carries it; read the other way by vat_refusal."""


def rutor_to_momsuppgift(rutor: Mapping[str, Any]) -> dict[str, Any]:
  """Whole kronor from build_filed_amounts, never computed here: öre dropped per ruta (SFF 2011:1261 22 kap. 1 §) and ruta 49
  the net of those rutor. Taking the net from the öre figure triggers Skatteverket's FK009 when it drifts from the components.
  A zero ruta is left out (Skatteverket reads an absent field as 0); the net is always sent."""
  filed = reports_service.build_filed_amounts(rutor)
  amounts = filed["amounts"]
  result = {field: int(amounts[ruta]) for ruta, field in MOMSUPPGIFT_FIELD_BY_RUTA.items() if ruta != "ruta49" and amounts[ruta] != 0}
  return {**result, "summaMoms": int(filed["net"])}
