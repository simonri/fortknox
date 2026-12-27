"""The revisorspåteckning block of the iXBRL signature section, shared by the K2 and K3 documents (both taxonomies define the same fsign
concepts) (src/lib/bokslut/ixbrl/document/revisorspateckning-section.ts). What it says and why: ixbrl/revisorspateckning.py.

Layout, after the board's signatures:
  Revisorspåteckning
  Min (Vår) revisionsberättelse har lämnats <datum>.     (tagged date)
  Jag (Vi) har i denna avstyrkt att ... fastställs.      (vallista, hidden)
  <Revisionsbolag AB>                                    (ValtRevisionsbolagsnamn)
  <namn> / <titel>, one per revisor                      (UnderskriftRevisorspateckningTuple)
"""

from collections.abc import Mapping
from typing import Any

from api.annual_report.ixbrl.document.ix import FactWriter, TupleRef
from api.annual_report.ixbrl.document.xml import el, escape_text
from api.annual_report.ixbrl.revisorspateckning import AUDITOR_OPINION_DEFINITIONS, pateckning_datum, pateckning_lead, pateckning_mening
from api.annual_report.ixbrl.taxonomy.registry import TaxonomyRegistry
from api.common.zod import js_trim

_TUPLE = "UnderskriftRevisorspateckningTuple"


def render_revisorspateckning(writer: FactWriter, registry: TaxonomyRegistry, pateckning: Mapping[str, Any] | None, context_ref: str) -> str:
  """The påteckning (an IxbrlRevisorspateckning as plain data), or '' when there is none. `context_ref` is the räkenskapsår's duration
  context: every fsign concept is a duration concept."""
  if not pateckning or not pateckning["revisorer"]:
    return ""
  revisorer, firm, opinion = pateckning["revisorer"], pateckning["revisionsbolag"], pateckning["opinion"]
  datum = pateckning_datum([revisor["signed_date"] for revisor in revisorer])
  # Without an answered opinion nothing is tagged: guessing "utan modifierade uttalanden" would file a statement the revisor never made.
  # Preflight ACC-REVISOR-OPINION blocks the submission until it is answered.
  definition = AUDITOR_OPINION_DEFINITIONS[opinion] if opinion else None
  if datum is None:
    date_text = "[datum saknas]"
  elif definition is None:
    date_text = escape_text(datum)
  else:
    wording = "AvvikerStandardutformning" if definition.modified else "EnligtStandardutformning"
    date_text = writer.date(f"RevisorspateckningRevisionsberattelse{wording}", context_ref, datum)

  parts = [el("h3", {}, "Revisorspåteckning"), el("p", {}, f"{escape_text(pateckning_lead(len(revisorer), bool(firm)))} {date_text}.")]
  mening = pateckning_mening(opinion, len(revisorer), bool(firm))
  if mening and definition and definition.member:
    writer.hidden_enum("RevisorspateckningRevisionsberattelseAvstyrktResultatrakningenBalansrakningenList", context_ref, f"se-mem-base:{definition.member}")
    parts.append(el("p", {}, escape_text(mening)))
  if firm:
    parts.append(el("p", {}, writer.text_plain("ValtRevisionsbolagsnamn", context_ref, firm)))

  declarations: list[str] = []
  signatures: list[str] = []
  order_of = registry.tuples[_TUPLE].order_of
  for revisor in revisorer:
    tuple_id = writer.declare_tuple_id(_TUPLE)
    declarations.append(writer.tuple_declaration(_TUPLE, tuple_id))

    def member(name: str, value: str, tuple_id: str = tuple_id) -> str:
      return writer.text_plain(name, context_ref, value, in_tuple=TupleRef(tuple_id, order_of(name)))

    inner = [
      el("span", {"class": "sig"}, escape_text(js_trim(f"{revisor['first_name']} {revisor['last_name']}"))),
      "<br/>",
      member("UnderskriftHandlingTilltalsnamn", revisor["first_name"]),
      " ",
      member("UnderskriftHandlingEfternamn", revisor["last_name"]),
      "<br/>",
      member("UnderskriftHandlingTitel", revisor["titel"]),
    ]
    if revisor["huvudansvarig"] is not None:
      name = "UnderskriftRevisorspateckningRevisorHuvudansvarig"
      writer.hidden_boolean(name, context_ref, revisor["huvudansvarig"], in_tuple=TupleRef(tuple_id, order_of(name)))
    signatures.append(el("div", {"class": "ar-sign-name"}, "".join(inner)))
  return "\n".join([*parts, "\n".join(declarations), "\n".join(signatures)])
