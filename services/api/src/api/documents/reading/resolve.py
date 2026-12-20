"""Resolve what is stored about one document (and its inbox item) into one DocumentReading
(src/lib/documents/reading/resolve.ts).

PRECEDENCE, field by field: person > xml > model > door.
  1. person: a person's correction, i.e. the reading people book from (the inbox item's extracted_data, else the
     document's) differs from the machine reading it started as, or a correction marked the field (personFields),
     which a new reading carries over and never changes. A person decided, so it stands even over the XML (Ditt val).
  2. xml: the parsed Peppol UBL (Exakt): the sender's own data outranks any model's reading of a rendering.
  3. model: the model's reading (vision or text, by what the model was handed), Stark when another source
     corroborates it, else Trolig.
  4. door: what the door recorded (the Peppol sender endpoint as the seller's organisationsnummer), only where nothing
     read the document.

One exception, document_type: its value is the inbox's existing kind rule (resolve_inbox_kind, documents/inbox_kind.py),
where a declared kind (the +lev / +ver tag, the type Arkiv queued it as, a person's type in Dokument) outranks the
model's classification. The reading does not decide the kind a second way; it only says which input decided it.

Which machine reading a correction is measured against:
  - a Peppol item: the delivery's mapping of the UBL;
  - otherwise: the model's reading of the document (model_reading while it is current, else extracted_data when a model
    wrote it, see documents/model_reading.py);
  - a document the model never read (the extraction was skipped or failed): the empty reading an unread item starts
    from, so every value on it was typed by a person;
  - none of these (an item from before the document kept the model's reading): no correction can be told apart, every
    value is attributed to the model and the reading says so (note origin_unknown).
A reading an agent supplied (gnubok_set_inbox_extracted_data, which marks it with confidence 0.95) is a machine reading,
never a person's choice.

Pure: no session, no I/O. load.py fetches the rows.
"""

import math
from collections.abc import Callable
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict

from api.common.js_regex import js_re
from api.documents.inbox_kind import InboxDocumentKind, is_inbox_document_kind, resolve_inbox_kind
from api.documents.intake_sources import intake_source_for_inbox_item, intake_source_from_upload_source
from api.documents.model_reading import is_model_extraction, model_reading_of
from api.documents.person_corrections import person_field_paths
from api.documents.reading.assemble import (
  ArkivRecord,
  CorroborationContext,
  ReadingValueMap,
  SupplierCard,
  arkiv_agreement,
  corroborations_for,
  fields_at_paths,
  holds_key,
  inbox_kind_of_doc_type,
  prepaid_deduction,
  project_extraction,
  same_value,
  xml_values,
)
from api.documents.reading.types import (
  READING_FIELD_NAMES,
  DocumentReading,
  ReadingDoor,
  ReadingField,
  ReadingFieldName,
  ReadingFields,
  ReadingNote,
  ReadingSource,
)
from api.money import to_double


class ReadingItemRow(TypedDict):
  """The inbox item columns a reading needs."""

  id: str
  document_id: NotRequired[str | None]
  source: NotRequired[str | None]
  extracted_data: NotRequired[Any]
  extraction_skipped: NotRequired[bool | None]
  kind_hint: NotRequired[str | None]
  channel_context: NotRequired[dict[str, Any] | None]
  email_from: NotRequired[str | None]
  email_received_at: NotRequired[str | None]
  matched_supplier_id: NotRequired[str | None]


# The document_attachments columns a reading needs (DocumentReadingRow's, plus these): id, mime_type, file_name,
# upload_source, doc_type, extracted_data, extraction_model, extracted_at, model_reading.
type ReadingDocumentRow = dict[str, Any]


class ReadingInputs(TypedDict):
  item: ReadingItemRow | None
  document: ReadingDocumentRow | None
  # The parsed UBL of a Peppol item, when its archive row was found.
  peppol: Any
  # The delivery's own UBL mapping (invoices/peppol_inbox_delivery.py), passed in: the invoicing block owns it and this
  # block may not import it. Without it a Peppol item is read without its xml source.
  peppol_to_extraction: NotRequired[Callable[[Any], dict[str, Any]] | None]
  # The document's current Arkiv record, when it has one.
  arkiv: ArkivRecord | None
  # The matched supplier's card, when the item has one.
  supplier: SupplierCard | None


# The marker gnubok_set_inbox_extracted_data puts on an agent-supplied reading (the extractor writes 1 or 0).
AGENT_READING_CONFIDENCE = 0.95

# What an unread inbox item starts from (emptyResult in extract-invoice-fields.ts): only the default currency.
_UNREAD_SKELETON: dict[str, Any] = {"invoice": {"currency": "SEK"}}


def _is_number(value: object) -> bool:
  return isinstance(value, int | float | Decimal) and not isinstance(value, bool)


def reader_of(mime_type: str | None) -> Literal["text", "vision"]:
  """What the model was handed: text only for a mail body or a text file, the file itself (pages it looks at) for a
  PDF or a photo. No document: a file."""
  if not mime_type:
    return "vision"
  return "text" if mime_type.startswith("text/") or mime_type == "application/xhtml+xml" else "vision"


def _never_read(item: ReadingItemRow | None, document: ReadingDocumentRow | None) -> bool:
  if item is not None and item.get("extraction_skipped") is True:
    return True
  stamp = document.get("extraction_model") if document else None
  return isinstance(stamp, str) and len(stamp) > 0 and not is_model_extraction(stamp)


class _Origins(TypedDict):
  # The reading people book from.
  current: dict[str, Any] | None
  # The machine reading a correction is measured against; None when none can be.
  baseline: dict[str, Any] | None
  # The model's (or an agent's) reading, for the fields the XML does not hold.
  model: dict[str, Any] | None
  notes: list[ReadingNote]


def _is_peppol_item(item: ReadingItemRow | None) -> bool:
  if item is None:
    return False
  context = item.get("channel_context")
  return item.get("source") == "peppol" or (isinstance(context, dict) and context.get("channel") == "peppol")


def _origins_of(inputs: ReadingInputs, xml_extraction: dict[str, Any] | None) -> _Origins:
  item, document = inputs["item"], inputs["document"]
  own_reading = item.get("extracted_data") if item is not None else None
  document_reading = document.get("extracted_data") if document else None
  current = own_reading if isinstance(own_reading, dict) else document_reading if isinstance(document_reading, dict) else None
  notes: list[ReadingNote] = []
  confidence = current.get("confidence") if current is not None else None
  agent = _is_number(confidence) and to_double(confidence) == AGENT_READING_CONFIDENCE
  if agent:
    notes.append("agent_reading")
  kept_reading = model_reading_of(document)
  kept = kept_reading["extracted_data"] if kept_reading else None

  if xml_extraction is not None:
    return {"current": current, "baseline": None if agent else xml_extraction, "model": current if agent else kept, "notes": notes}
  if _is_peppol_item(item):
    notes.append("structured_source_missing")
  if agent:
    return {"current": current, "baseline": None, "model": current, "notes": notes}
  if kept is not None:
    return {"current": current, "baseline": kept, "model": kept, "notes": notes}
  if _never_read(item, document):
    return {"current": current, "baseline": _UNREAD_SKELETON, "model": None, "notes": notes}
  if current is not None:
    notes.append("origin_unknown")
  return {"current": current, "baseline": None, "model": current, "notes": notes}


# A person's value per field; None is a value a person cleared.
type _PersonValues = dict[ReadingFieldName, Any]


def _person_values(origins: _Origins) -> _PersonValues:
  """The fields a person changed: where the reading people book from holds the field (holds_key) and either a
  person's correction marked it (personFields, documents/person_corrections.py: it stays theirs when a new reading
  agrees with it) or it differs from the machine reading it started as."""
  current, baseline = origins["current"], origins["baseline"]
  if current is None:
    return {}
  marked = fields_at_paths(person_field_paths(current))
  if baseline is None and not marked:
    return {}
  now = project_extraction(current)
  before = project_extraction(baseline) if baseline is not None else None
  changed: _PersonValues = {}
  for field in READING_FIELD_NAMES:
    if not holds_key(current, field):
      continue
    if field in marked or (before is not None and not same_value(field, now.get(field), before.get(field))):
      changed[field] = now.get(field)
  return changed


_PEPPOL_ORG_ENDPOINT = js_re(r"^0007:(\d{10})$")


def _door_values(item: ReadingItemRow | None) -> ReadingValueMap:
  """The door's own evidence for a field: a Peppol sender endpoint under scheme 0007 is a Swedish
  organisationsnummer."""
  context = item.get("channel_context") if item is not None else None
  endpoint = context.get("peppol_sender_endpoint") if isinstance(context, dict) else None
  match = _PEPPOL_ORG_ENDPOINT.match(endpoint) if isinstance(endpoint, str) else None
  return {"seller_legal_registration_identifier": match.group(1)} if match else {}


def _first(*values: Any) -> Any:
  """`a ?? b ?? ... ?? null`."""
  return next((v for v in values if v is not None), None)


def _door_of(item: ReadingItemRow | None, document: ReadingDocumentRow | None) -> ReadingDoor:
  context = item.get("channel_context") if item is not None else None
  context = context if isinstance(context, dict) else None
  if item is not None:
    intake = intake_source_for_inbox_item(
      {
        "source": item.get("source"),
        "channel_context": context,
        "document_upload_source": document.get("upload_source") if document else None,
        "document_file_name": document.get("file_name") if document else None,
      }
    )
  else:
    intake = intake_source_from_upload_source(
      document.get("upload_source") if document else None, {"file_name": document.get("file_name") if document else None}
    )
  ctx = context or {}
  return {
    "intake_source": intake,
    "sender": _first(ctx.get("peppol_sender_endpoint"), ctx.get("mail_from"), item.get("email_from") if item is not None else None),
    "received_at": _first(ctx.get("mail_received_at"), item.get("email_received_at") if item is not None else None),
  }


class _Picked(TypedDict):
  value: Any
  tier: Literal["person", "xml", "model", "door"]


def _located(field: ReadingFieldName, value: Any, arkiv: ArkivRecord | None) -> dict[str, Any]:
  if value is None:
    return {}
  agreement = arkiv_agreement(field, value, arkiv)
  return {k: agreement[k] for k in ("page", "quote") if k in agreement}  # type: ignore[literal-required]


def _machine_field(field: ReadingFieldName, value: Any, source: ReadingSource, ctx: CorroborationContext, *, corroborate: bool) -> ReadingField:
  corroborated = corroborations_for(field, value, ctx) if corroborate else []
  out: ReadingField = {"value": value, "source": source, "evidence": "stark" if corroborated else "trolig", **_located(field, value, ctx["arkiv"])}  # type: ignore[typeddict-item]
  if corroborated:
    out["corroborated_by"] = corroborated
  return out


def _document_type_field(
  inputs: ReadingInputs, origins: _Origins, person: _PersonValues, xml: ReadingValueMap | None, reader: ReadingSource
) -> ReadingField | None:
  item = inputs["item"]
  effective = origins["current"] if origins["current"] is not None else origins["model"]
  value = resolve_inbox_kind({"kind_hint": item.get("kind_hint") if item is not None else None, "extracted_data": effective})
  if not value:
    return None
  if person.get("document_type") == value:
    return {"value": value, "source": "person", "evidence": "ditt_val"}
  if xml is not None and xml.get("document_type") == value:
    return {"value": value, "source": "xml", "evidence": "exakt"}
  kind_hint = item.get("kind_hint") if item is not None else None
  hint: InboxDocumentKind | None = kind_hint if is_inbox_document_kind(kind_hint) else None
  model_kind = project_extraction(origins["model"]).get("document_type")
  if hint == value:
    if model_kind == value:
      return {"value": value, "source": "door", "evidence": "stark", "corroborated_by": ["declared_kind"]}
    return {"value": value, "source": "door", "evidence": "trolig"}
  # No machine read it (the model never ran): the kind follows from what a person typed, a credit's amounts say.
  if origins["model"] is None and xml is None and origins["current"] is not None:
    return {"value": value, "source": "person", "evidence": "ditt_val"}
  # The model's kind, or its amounts read as a credit: only an independent classifier corroborates it.
  document = inputs["document"]
  if inbox_kind_of_doc_type(document.get("doc_type") if document else None) == value:
    return {"value": value, "source": reader, "evidence": "stark", "corroborated_by": ["second_reading"]}
  return {"value": value, "source": reader, "evidence": "trolig"}


def _rounding_of(reading: dict[str, Any] | None) -> Any:
  totals = reading.get("totals") if reading else None
  value = totals.get("roundingAmount") if isinstance(totals, dict) else None
  return value if _is_number(value) and math.isfinite(to_double(value)) else None


def resolve_document_reading(inputs: ReadingInputs) -> DocumentReading:
  """The one reading of a document and its inbox item."""
  item, document, peppol, arkiv, supplier = inputs["item"], inputs["document"], inputs["peppol"], inputs["arkiv"], inputs["supplier"]
  to_extraction = inputs.get("peppol_to_extraction")
  xml = xml_values(peppol, to_extraction) if peppol is not None and to_extraction is not None else None
  origins = _origins_of(inputs, xml["extraction"] if xml else None)
  reader = reader_of(document.get("mime_type") if document else None)

  person = _person_values(origins)
  model = project_extraction(origins["model"])
  door = _door_values(item)

  # Lines only from a structured door (field rule 2026-09-27): never a model's reading of them.
  model.pop("invoice_lines", None)
  if xml is None:
    person.pop("invoice_lines", None)

  picked: dict[ReadingFieldName, _Picked] = {}
  for field in READING_FIELD_NAMES:
    if field == "document_type":
      continue
    if field in person:
      picked[field] = {"value": person[field], "tier": "person"}
    elif xml is not None and xml["values"].get(field) is not None:
      picked[field] = {"value": xml["values"][field], "tier": "xml"}
    elif model.get(field) is not None:
      picked[field] = {"value": model[field], "tier": "model"}
    elif door.get(field) is not None:
      picked[field] = {"value": door[field], "tier": "door"}

  resolved: ReadingValueMap = {field: pick["value"] for field, pick in picked.items() if pick["value"] is not None}
  current_or_model = origins["current"] if origins["current"] is not None else origins["model"]
  rounding = _rounding_of(origins["current"])
  ctx: CorroborationContext = {
    "values": resolved,
    "arkiv": arkiv,
    "supplier": supplier,
    "rounding_amount": rounding if rounding is not None else _rounding_of(origins["model"]),
    "prepaid_amount": prepaid_deduction(current_or_model.get("totals") if current_or_model else None),
  }
  # A total promoted from the document's one prominent amount is fallback-grade (InvoiceExtractionResult.totalSource).
  promoted_total = origins["model"] is not None and origins["model"].get("totalSource") == "prominent"

  fields: ReadingFields = {}
  for field, pick in picked.items():
    if pick["tier"] == "person":
      fields[field] = {"value": pick["value"], "source": "person", "evidence": "ditt_val", **_located(field, pick["value"], arkiv)}  # type: ignore[typeddict-item]
    elif pick["tier"] == "xml":
      fields[field] = {"value": pick["value"], "source": "xml", "evidence": "exakt"}
    elif pick["tier"] == "model":
      fields[field] = _machine_field(field, pick["value"], reader, ctx, corroborate=not (field == "amount_due_for_payment" and promoted_total))
    else:
      fields[field] = _machine_field(field, pick["value"], "door", ctx, corroborate=True)
  document_type = _document_type_field(inputs, origins, person, xml["values"] if xml else None, reader)
  if document_type:
    fields["document_type"] = document_type

  return {
    "document_id": _first(document.get("id") if document else None, item.get("document_id") if item is not None else None),
    "inbox_item_id": item["id"] if item is not None else None,
    "fields": _ordered_fields(fields),
    "door": _door_of(item, document),
    "notes": origins["notes"],
  }


def _ordered_fields(fields: ReadingFields) -> ReadingFields:
  """The fields in READING_TERMS order, so every reading reads the same way."""
  return {field: fields[field] for field in READING_FIELD_NAMES if fields.get(field)}
