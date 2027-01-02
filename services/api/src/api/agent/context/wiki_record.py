"""A wiki record page, read off gnubok_get_record's answer (port of src/lib/agent-context/wiki-record.ts).

The page at /wiki/<kind>/<id> shows the record an agent opens with get_record, from get_record itself (api.agent.context.wiki_load): no second
column list, so the page and the agent read the same fields, links and decision. This module only turns that answer into the page's rows.

Kinds: document and journal_entry for every company; agreement, party and fact where the company brain is on (the tool refuses them
otherwise).
"""

import re
from collections.abc import Callable, Mapping
from typing import Any, Final, Literal, TypedDict, TypeGuard, get_args

from api.common.js_error import as_js, js_str
from api.common.js_json import js_stringify
from api.common.zod import js_trim

type WikiRecordKind = Literal["document", "journal_entry", "agreement", "party", "fact"]

WIKI_RECORD_KINDS: Final[tuple[WikiRecordKind, ...]] = get_args(WikiRecordKind.__value__)
# The kinds get_record opens only where the company brain is on (the arkiv flag).
BRAIN_RECORD_KINDS: Final = frozenset({"agreement", "party", "fact"})

_UUID: Final = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE | re.ASCII)
_REF_KIND: Final = re.compile(r"[a-z_]+")

# Where a field comes from: the books, the archive (the file and what was read from it) or a register.
type RecordFieldSource = Literal["ledger", "archive", "register"]


class RecordField(TypedDict):
  # One of the labels of wiki.record.fields in the web app's messages.
  label: str
  value: str
  source: RecordFieldSource


class RecordLink(TypedDict):
  # Why the two records are linked, in the page's words (wiki.record.relations): what the other record is to this one.
  relation: str
  target_kind: str
  target_id: str | None
  # A name for the other record where the answer carries one (a file name, a title).
  label: str | None
  # How the link was made, as the writer recorded it; None when nothing was recorded.
  basis: str | None
  href: str | None
  # A later copy of the same file: counted once.
  duplicate: bool


class WikiRecordView(TypedDict):
  kind: WikiRecordKind
  id: str
  record_ref: str
  # The page title: the voucher, the file name, the title or name; None when the record carries none.
  title: str | None
  fields: list[RecordField]
  links: list[RecordLink]
  # Who kept the record current: the decision that booked it and the staged operation behind it.
  maintainer: dict[str, Any] | None
  # get_record could not read the links (it says so instead of failing the read).
  links_unavailable: bool
  native_href: str | None


def is_wiki_record_kind(kind: str) -> TypeGuard[WikiRecordKind]:
  return kind in WIKI_RECORD_KINDS


def is_record_id(record_id: str) -> bool:
  return _UUID.fullmatch(record_id) is not None


def wiki_record_href(kind: str, record_id: str) -> str:
  """The wiki address of a record."""
  return f"/wiki/{kind}/{record_id}"


def linked_record_href(kind: str, record_id: str) -> str | None:
  """The page a linked record opens: its wiki page where the wiki has one, else the record's own page in the app; None when neither exists."""
  if not is_record_id(record_id):
    return None
  if is_wiki_record_kind(kind):
    return wiki_record_href(kind, record_id)
  match kind:
    case "transaction" | "bank_transaction":
      return f"/transactions?highlight={record_id}"
    case "invoice":
      return f"/invoices/{record_id}"
    case "supplier_invoice":
      return f"/supplier-invoices/{record_id}"
    case "skattekonto_transaction":
      return "/skattekonto"
    case _:
      return None


def native_record_href(kind: str, record_id: str) -> str | None:
  """The record's own page in the app (the verifikat page, the file itself), for the top bar."""
  match kind:
    case "journal_entry":
      return f"/bookkeeping/{record_id}"
    case "document":
      return f"/api/documents/{record_id}/inline"
    case "agreement":
      return f"/arkiv/avtal/{record_id}"
    case _:
      return None


def parse_record_ref(ref: Any) -> tuple[str, str] | None:
  """ "<kind>:<uuid>" to its parts; None for anything else."""
  if not isinstance(ref, str):
    return None
  kind, _, record_id = ref.partition(":")
  return (kind, record_id) if _REF_KIND.fullmatch(kind) and is_record_id(record_id) else None


def _str(value: Any) -> str | None:
  return value if isinstance(value, str) and js_trim(value) else None


def _objects(value: Any) -> list[Mapping[str, Any]]:
  return [entry for entry in value if isinstance(entry, Mapping)] if isinstance(value, list) else []


def _field(label: str, value: Any, source: RecordFieldSource) -> list[RecordField]:
  if value is None or value == "" or isinstance(value, Mapping | list):
    return []
  return [{"label": label, "value": js_str(as_js(value)), "source": source}]


def _link(relation: str, kind: str, record_id: str | None, *, label: str | None = None, basis: str | None = None, duplicate: bool = False) -> RecordLink:
  return {
    "relation": relation,
    "target_kind": kind,
    "target_id": record_id,
    "label": label,
    "basis": basis,
    "href": linked_record_href(kind, record_id) if record_id else None,
    "duplicate": duplicate,
  }


def _ref_link(raw: Mapping[str, Any], fallback_relation: str) -> RecordLink | None:
  """A link written as a record_ref (brain links, and every record's links once every record returns them)."""
  ref = parse_record_ref(raw.get("record_ref"))
  if ref is None:
    return None
  return _link(_str(raw.get("relation")) or fallback_relation, *ref, basis=_str(raw.get("basis")), label=_str(raw.get("title")) or _str(raw.get("label")))


# journal_entry's compact voucher links (api.links): the relation, the kind and the id's key of each.
_VOUCHER_LINKS: Final[Mapping[Any, tuple[str, str, str | None]]] = {
  "bank_transaction": ("bank_row", "transaction", "transaction_id"),
  "document": ("underlag", "document", "document_id"),
  "invoice_payment": ("invoice_payment", "invoice", "invoice_id"),
  "supplier_invoice_payment": ("supplier_invoice_payment", "supplier_invoice", "supplier_invoice_id"),
  "ledger_settlement": ("settlement", "ledger_settlement", None),
}


def _voucher_link(raw: Mapping[str, Any]) -> RecordLink | None:
  kind = raw.get("kind")
  known = _VOUCHER_LINKS.get(kind) if isinstance(kind, str) else None
  if known is None:
    return None
  relation, target, key = known
  return _link(relation, target, _str(raw.get(key)) if key else None, basis=_str(raw.get("basis")))


def _maintainer_of(decision: Any) -> dict[str, Any] | None:
  decided_by = decision.get("decided_by") if isinstance(decision, Mapping) else None
  if not isinstance(decided_by, Mapping):
    return None
  proposed = decision.get("proposed_by")
  operation_id = _str(proposed.get("pending_operation_id")) if isinstance(proposed, Mapping) else None
  return {
    "decided_at": _str(decision.get("decided_at")),
    "outcome": _str(decision.get("outcome")),
    "decided_by": {"actor_type": _str(decided_by.get("actor_type")) or "user", "label": _str(decided_by.get("label"))},
    "proposed_by": {
      "actor_type": _str(proposed.get("actor_type")) or "agent",
      "label": _str(proposed.get("label")),
      "model": _str(proposed.get("model")),
      "pending_operation_id": operation_id,
    }
    if operation_id
    else None,
    "agent_reason": _str(decision.get("agent_reason")),
  }


def _dedupe(links: list[RecordLink | None]) -> list[RecordLink]:
  """Every link once: the same record named twice (a document and its link row) keeps the one with a basis."""
  out: list[RecordLink] = []
  for link in links:
    if link is None:
      continue
    same = (other for other in out if other["target_id"] == link["target_id"] and other["target_kind"] == link["target_kind"])
    twin = next(same, None) if link["target_id"] else None
    if twin is None:
      out.append(link)
      continue
    twin["basis"] = link["basis"] if twin["basis"] is None else twin["basis"]
    twin["label"] = link["label"] if twin["label"] is None else twin["label"]
    twin["duplicate"] = twin["duplicate"] or link["duplicate"]
  return out


type _Described = tuple[str | None, list[RecordField], list[RecordLink | None]]


def _journal_entry(body: Mapping[str, Any], ref_links: list[RecordLink | None]) -> _Described:
  documents = [
    _link("underlag", "document", _str(d.get("document_id")), label=_str(d.get("file_name")), duplicate=_str(d.get("duplicate_of")) is not None)
    for d in _objects(body.get("documents"))
  ]
  compact = [_voucher_link(link) for link in _objects(body.get("links")) if not link.get("record_ref")]
  books = [_ref_link(entry, "linked") for entry in _objects(body.get("books"))]
  fields = [field for name in ("voucher", "entry_date", "description") for field in _field(name, body.get(name), "ledger")]
  return _str(body.get("voucher")), fields, [*documents, *compact, *ref_links, *books]


def _document(body: Mapping[str, Any], ref_links: list[RecordLink | None]) -> _Described:
  entry, agreement = _str(body.get("journal_entry_id")), parse_record_ref(body.get("agreement_ref"))
  named = (("doc_type", "doc_type"), ("received", "created_at"), ("page_count", "page_count"), ("admission_state", "admission_state"))
  return (
    _str(body.get("file_name")),
    [field for label, key in named for field in _field(label, body.get(key), "archive")],
    [_link("verifikat", "journal_entry", entry) if entry else None, *ref_links, _link("agreement", *agreement) if agreement else None],
  )


def _agreement(body: Mapping[str, Any], ref_links: list[RecordLink | None]) -> _Described:
  raw = body.get("counterparty")
  counterparty = raw if isinstance(raw, Mapping) else {}
  name = _str(counterparty.get("name"))
  party, source = parse_record_ref(counterparty.get("party_ref")), parse_record_ref(body.get("source_document_ref"))
  amount = body.get("amount")
  stated = None if amount is None else " ".join(part for part in (js_str(as_js(amount)), _str(body.get("currency"))) if part is not None)
  named = (
    ("agreement_kind", body.get("kind")),
    ("status", body.get("status")),
    ("counterparty", name),
    ("starts_on", body.get("starts_on")),
    ("ends_on", body.get("ends_on")),
    ("amount", stated),
  )
  return (
    _str(body.get("title")),
    [field for label, value in named for field in _field(label, value, "archive")],
    [
      _link("counterparty", *party, label=name) if party else None,
      _link("source_document", *source) if source else None,
      *ref_links,
    ],
  )


def _party(body: Mapping[str, Any], ref_links: list[RecordLink | None]) -> _Described:
  documents = [_ref_link(document, "document") for document in _objects(body.get("documents"))]
  agreements = [_ref_link(agreement, "agreement") for agreement in _objects(body.get("agreements"))]
  named = (("org_number", "org_number"), ("party_kind", "kind"), ("status", "status"))
  return (
    _str(body.get("display_name")) or _str(body.get("legal_name")),
    [field for label, key in named for field in _field(label, body.get(key), "register")],
    [*documents, *agreements, *ref_links],
  )


def _fact(body: Mapping[str, Any], _ref_links: list[RecordLink | None]) -> _Described:
  subject, value = parse_record_ref(body.get("subject_ref")), body.get("value")
  source_document = _str(body.get("source_document_id"))
  named = (
    ("predicate", body.get("predicate")),
    ("value", js_stringify(value) if isinstance(value, Mapping | list) else value),
    ("valid_from", body.get("valid_from")),
    ("status", body.get("status")),
  )
  return (
    _str(body.get("label")) or _str(body.get("predicate")),
    [field for label, stated in named for field in _field(label, stated, "archive")],
    [
      _link("linked", *subject) if subject and subject[0] != "company" else None,
      _link("source_document", "document", source_document) if source_document else None,
    ],
  )


_DESCRIBE: Final[Mapping[WikiRecordKind, Callable[[Mapping[str, Any], list[RecordLink | None]], _Described]]] = {
  "journal_entry": _journal_entry,
  "document": _document,
  "agreement": _agreement,
  "party": _party,
  "fact": _fact,
}


def describe_record(kind: WikiRecordKind, record_id: str, answer: Mapping[str, Any]) -> WikiRecordView:
  """get_record's answer for one record as the page shows it. Raises when the answer is not for this kind."""
  body = answer.get(kind)
  if not isinstance(body, Mapping):
    raise ValueError(f"get_record answered no {kind}")
  # Links in the record_ref shape (relation + record_ref) on any kind; read before the kind's own.
  ref_links = [_ref_link(link, "linked") for link in _objects(body.get("links")) if link.get("record_ref")]
  title, fields, links = _DESCRIBE[kind](body, ref_links)
  is_entry = kind == "journal_entry"
  return {
    "kind": kind,
    "id": record_id,
    "record_ref": f"{kind}:{record_id}",
    "title": title,
    "fields": fields,
    "links": _dedupe(links),
    "maintainer": _maintainer_of(body.get("decision")) if is_entry else None,
    "links_unavailable": is_entry and body.get("links_unavailable") is True,
    "native_href": native_record_href(kind, record_id),
  }
