"""Inline-XBRL fact emission primitives (src/lib/bokslut/ixbrl/document/ix.ts).

A FactWriter is scoped to one document. It
- validates every emitted fact against the generated taxonomy registry (an unknown concept, a wrong period type or a wrong datatype
  raises when the document is generated instead of earning a 4001/4008 from Bolagsverket),
- tracks which contexts and units were referenced so the ix:header only declares what the document uses (TA §2.17),
- collects ix:hidden facts (vallistor per TA §2.15/§3.9.3).

Naming follows TA §2.16: contexts period0/period1/..., balans0/balans1/..., units SEK / procent and the entry point's unit for
medelantal anställda (antal-anstallda under K2, antal-personer under K3)."""

import re
from dataclasses import dataclass
from typing import NamedTuple

from api.annual_report.ixbrl.document.xml import Attrs, el, escape_text, format_percent_abs, format_sek_abs, self_closing, to_fixed1, whole
from api.annual_report.ixbrl.entry_points import TaxonomyEntryPoint
from api.annual_report.ixbrl.taxonomy.registry import TaxonomyConcept, TaxonomyRegistry, TaxonomyTuple, must_get_concept
from api.annual_report.ixbrl.whole_kronor import round_thousands
from api.money import Number, to_double

_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)
_UNIT_MEASURES = {"SEK": "iso4217:SEK", "procent": "xbrli:pure"}
_MONETARY = "xbrli:monetaryItemType"


class _Duration(NamedTuple):
  start: str
  end: str


class _Instant(NamedTuple):
  day: str


class _Stated(NamedTuple):
  """How an amount is stated (TA §2.10.2, §2.10.3)."""

  decimals: str
  scale: str


_WHOLE_KRONOR = _Stated("0", "0")
_THOUSAND_KRONOR = _Stated("-3", "3")


@dataclass(frozen=True)
class TupleRef:
  """The tuple a fact is a member of, and its place in it."""

  id: str
  order: str

  def attrs(self) -> Attrs:
    return {"tupleRef": self.id, "order": self.order}


class FactWriter:
  def __init__(self, entry_point: TaxonomyEntryPoint, registry: TaxonomyRegistry, entity_org_number: str) -> None:
    self._entry_point = entry_point
    self._registry = registry
    self._entity_org_number = entity_org_number
    self._contexts: dict[str, _Duration | _Instant] = {}
    self._used_contexts: set[str] = set()
    self._used_units: set[str] = set()
    self._hidden_facts: list[str] = []
    self._tuple_counter = 0

  # Contexts

  def add_duration_context(self, context_id: str, start_date: str, end_date: str) -> None:
    self._contexts[context_id] = _Duration(start_date, end_date)

  def add_instant_context(self, context_id: str, instant: str) -> None:
    self._contexts[context_id] = _Instant(instant)

  def has_context(self, context_id: str) -> bool:
    return context_id in self._contexts

  def _resolve_context(self, context_id: str, concept: TaxonomyConcept, name: str) -> None:
    context = self._contexts.get(context_id)
    if context is None:
      raise ValueError(f'Fact {name}: context "{context_id}" is not declared')
    if concept.period_type == "duration" and isinstance(context, _Instant):
      raise ValueError(f'Fact {name}: duration concept tagged with instant context "{context_id}"')
    if concept.period_type == "instant" and isinstance(context, _Duration):
      raise ValueError(f'Fact {name}: instant concept tagged with duration context "{context_id}"')
    self._used_contexts.add(context_id)

  def _qname(self, concept: TaxonomyConcept, name: str) -> str:
    if concept.ns not in self._entry_point.namespaces:
      raise ValueError(f'Fact {name}: namespace prefix "{concept.ns}" missing from entry point')
    return f"{concept.ns}:{name}"

  # Numeric facts

  def money(self, name: str, context_ref: str, value: Number, *, display_minus: bool = False) -> str:
    """Whole-SEK monetary fact. `value` is oriented to the concept's natural balance (credit-positive for credit concepts,
    debit-positive for debit concepts); a negative value gets the `sign="-"` attribute per TA §2.10.6. `display_minus` prints a
    presentational minus before the element (costs in the RR)."""
    return self._monetary(name, context_ref, whole(value), _WHOLE_KRONOR, display_minus=display_minus)

  def money_thousands(self, name: str, context_ref: str, value: Number) -> str:
    """The same fact stated in thousands of kronor (TA §2.10.3: scale 3, decimals -3). `value` is the whole-krona amount, oriented as
    for money(); the text is the amount in tkr, a half away from zero, so the fact never lies more than 500 kr from a whole-krona
    fact of the same concept and context elsewhere in the document (TA §2.7.3).

    An amount of exactly 0 kr is a whole-krona zero, as in Bolagsverket's K2 example 1 (its flerårsöversikt in tkr tags a 0
    unscaled). An amount under 500 kr prints "0" too but keeps the tkr precision: a whole-krona zero would contradict the kronor
    fact."""
    kronor = whole(value)
    if kronor == 0:
      return self._monetary(name, context_ref, 0, _WHOLE_KRONOR)
    return self._monetary(name, context_ref, int(round_thousands(kronor)), _THOUSAND_KRONOR)

  def _monetary(self, name: str, context_ref: str, shown: int, stated: _Stated, *, display_minus: bool = False) -> str:
    """`shown` is the figure as printed: whole kronor, or thousands at scale 3."""
    concept = must_get_concept(self._registry, name)
    if concept.data_type != _MONETARY:
      raise ValueError(f"Fact {name}: money() used on {concept.data_type}")
    self._resolve_context(context_ref, concept, name)
    self._used_units.add("SEK")
    markup = el(
      "ix:nonFraction",
      {
        "contextRef": context_ref,
        "name": self._qname(concept, name),
        "unitRef": "SEK",
        "decimals": stated.decimals,
        "scale": stated.scale,
        "format": "ixt:numspacecomma",
        "sign": "-" if shown < 0 else None,
      },
      format_sek_abs(shown),
    )
    # The presentational minus is an XOR: a cost row (display_minus) with its natural sign shows "−X", but a DEVIATING cost (a
    # negative fact value, net income on a cost line) displays positive per the RR convention; conversely a deviating income row
    # displays "−X". A zero prints as 0 on every row, never as "−0".
    return f"−{markup}" if shown != 0 and display_minus != (shown < 0) else markup

  def percent(self, name: str, context_ref: str, value_pct: Number) -> str:
    """Percent fact (xbrli:pure) per TA §2.12: text "35,5", scale -2."""
    concept = must_get_concept(self._registry, name)
    if concept.data_type != "xbrli:pureItemType":
      raise ValueError(f"Fact {name}: percent() used on {concept.data_type}")
    self._resolve_context(context_ref, concept, name)
    self._used_units.add("procent")
    negative = to_double(value_pct) < 0
    markup = el(
      "ix:nonFraction",
      {
        "contextRef": context_ref,
        "name": self._qname(concept, name),
        "unitRef": "procent",
        "decimals": "3",
        "scale": "-2",
        "format": "ixt:numspacecomma",
        "sign": "-" if negative else None,
      },
      format_percent_abs(value_pct),
    )
    return f"−{markup}" if negative else markup

  def antal_anstallda(self, name: str, context_ref: str, value: Number) -> str:
    """Antal fact (medelantal anställda) per TA §2.14, one decimal."""
    concept = must_get_concept(self._registry, name)
    self._resolve_context(context_ref, concept, name)
    unit = self._entry_point.antal_anstallda
    self._used_units.add(unit.id)
    is_whole = to_double(value).is_integer()
    return el(
      "ix:nonFraction",
      {
        "contextRef": context_ref,
        "name": self._qname(concept, name),
        "unitRef": unit.id,
        "decimals": "0" if is_whole else "1",
        "scale": "0",
        "format": "ixt:numspacecomma",
      },
      str(whole(value)) if is_whole else to_fixed1(value),
    )

  # Non-numeric facts

  def text_plain(self, name: str, context_ref: str, content: str, *, in_tuple: TupleRef | None = None) -> str:
    """Plain-text fact; the content is escaped. A concept whose schema type is an enumeration only accepts its listed values
    (Bolagsverket rejects anything else as a schema error), so any other value fails generation here."""
    allowed = must_get_concept(self._registry, name).enumeration
    if allowed and content not in allowed:
      listed = ", ".join(f'"{value}"' for value in allowed)
      raise ValueError(f'Fact {name}: "{content}" is not an allowed value ({listed})')
    return self._non_numeric(name, context_ref, escape_text(content), in_tuple=in_tuple)

  def text_html(self, name: str, context_ref: str, inner_xhtml: str, *, continued_at: str | None = None) -> str:
    """Fact wrapping pre-built XHTML (<p>...</p> paragraphs)."""
    if must_get_concept(self._registry, name).enumeration:
      raise ValueError(f"Fact {name}: enumerated concept, emit it with text_plain() so its value is checked")
    return self._non_numeric(name, context_ref, inner_xhtml, continued_at=continued_at)

  def date(self, name: str, context_ref: str, iso_date: str, *, fact_id: str | None = None, in_tuple: TupleRef | None = None) -> str:
    """ISO date fact (TA §2.11: YYYY-MM-DD, no format attribute)."""
    if not _ISO_DATE.fullmatch(iso_date):
      raise ValueError(f'Fact {name}: "{iso_date}" is not an ISO date')
    return self._non_numeric(name, context_ref, iso_date, fact_id=fact_id, in_tuple=in_tuple)

  def _non_numeric(
    self,
    name: str,
    context_ref: str,
    inner: str,
    *,
    fact_id: str | None = None,
    in_tuple: TupleRef | None = None,
    continued_at: str | None = None,
  ) -> str:
    concept = must_get_concept(self._registry, name)
    if concept.kind != "item":
      raise ValueError(f"Fact {name}: is a tuple, not an item")
    self._resolve_context(context_ref, concept, name)
    return el(
      "ix:nonNumeric",
      {
        "contextRef": context_ref,
        "name": self._qname(concept, name),
        "id": fact_id,
        **(in_tuple.attrs() if in_tuple else {}),
        "continuedAt": continued_at,
      },
      inner,
    )

  # Vallistor (hidden enumeration facts, TA §2.15 / §3.9.3)

  def hidden_enum(self, name: str, context_ref: str, member_qname: str) -> None:
    concept = must_get_concept(self._registry, name)
    self._resolve_context(context_ref, concept, name)
    # The members live in the registry too (se-mem-base).
    member = member_qname.partition(":")[2]
    if member and member not in self._registry.concepts:
      raise ValueError(f"Vallista {name}: unknown member {member_qname}")
    self._hidden_facts.append(el("ix:nonNumeric", {"name": self._qname(concept, name), "contextRef": context_ref}, escape_text(member_qname)))

  def hidden_date(self, name: str, context_ref: str, iso_date: str) -> None:
    """Hidden date fact (räkenskapsårets första/sista dag in allmän information)."""
    self._hidden_facts.append(self.date(name, context_ref, iso_date))

  def hidden_boolean(self, name: str, context_ref: str, value: bool, *, in_tuple: TupleRef | None = None) -> None:
    """Hidden boolean fact (ArsredovisningEjTaggadInformation, TA §2.22), or a boolean member of a tuple (huvudansvarig revisor)."""
    concept = must_get_concept(self._registry, name)
    if concept.data_type != "xbrli:booleanItemType":
      raise ValueError(f"Fact {name}: hidden_boolean() used on {concept.data_type}")
    self._hidden_facts.append(self._non_numeric(name, context_ref, "true" if value else "false", in_tuple=in_tuple))

  # Tuples

  def _tuple(self, tuple_name: str) -> TaxonomyTuple:
    definition = self._registry.tuples.get(tuple_name)
    if definition is None:
      raise ValueError(f"Tuple {tuple_name} not in taxonomy registry")
    return definition

  def declare_tuple_id(self, tuple_name: str) -> str:
    self._tuple(tuple_name)
    self._tuple_counter += 1
    return f"{tuple_name}{self._tuple_counter}"

  def tuple_declaration(self, tuple_name: str, tuple_id: str) -> str:
    return self_closing("ix:tuple", {"name": f"{self._tuple(tuple_name).ns}:{tuple_name}", "tupleID": tuple_id})

  # Header

  def render_header(self) -> str:
    """The full ix:header (hidden, references, resources). Call after the body has been generated, so that only referenced contexts
    and units exist."""
    hidden = el("ix:hidden", {}, "\n".join(self._hidden_facts)) if self._hidden_facts else ""
    schema_refs = [self_closing("link:schemaRef", {"xlink:type": "simple", "xlink:href": href}) for href in self._entry_point.schema_refs]
    references = el("ix:references", {}, "\n".join(schema_refs))
    identifier = el("xbrli:identifier", {"scheme": "http://www.bolagsverket.se"}, escape_text(self._entity_org_number))
    entity = el("xbrli:entity", {}, identifier)

    contexts: list[str] = []
    for context_id in sorted(self._used_contexts):
      match self._contexts[context_id]:
        case _Duration(start, end):
          period = el("xbrli:startDate", {}, start) + el("xbrli:endDate", {}, end)
        case _Instant(day):
          period = el("xbrli:instant", {}, day)
      contexts.append(el("xbrli:context", {"id": context_id}, entity + el("xbrli:period", {}, period)))

    antal = self._entry_point.antal_anstallda
    measures = {**_UNIT_MEASURES, antal.id: antal.measure}
    units = [el("xbrli:unit", {"id": unit}, el("xbrli:measure", {}, measures[unit])) for unit in sorted(self._used_units)]
    resources = el("ix:resources", {}, "\n".join(contexts) + "\n" + "\n".join(units))
    header = "\n".join(part for part in (hidden, references, resources) if part)
    return el("div", {"style": "display:none"}, el("ix:header", {}, header))
