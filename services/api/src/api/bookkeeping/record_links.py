"""What one ledger record is tied to, for a reader that holds only that record (MCP gnubok_get_record): a bank row, a
customer invoice, a supplier invoice, a skattekonto row or a document (port of src/lib/links/record-links.ts). The read
side of the link tables the books already keep for every company; nothing here is a model's reading of a file (those
links, document_links, stay with the company brain).

Every link names the record it leads to as a record_ref (`<kind>:<uuid>`), so an agent can open it with the same tool,
and carries the basis the writer recorded (link_basis.py) where the link table has one. None is "not recorded" (links
written before 2026-10-16, or a table without a basis column), never a guess. A suggestion the matcher made but nobody
confirmed is relation 'suggested_match', never a link.

Every query filters by company_id and reads at most RECORD_LINK_LIMIT rows per link table, so a samlingsverifikat or a
much-paid invoice cannot blow up the answer.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal, NotRequired, TypedDict, cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.link_basis import LinkBasis, LinkEvidence, read_link_basis
from api.bookkeeping.rows import pg_row

RECORD_LINK_LIMIT = 50

# The record kinds a link can lead to that gnubok_get_record opens.
type LinkedRecordKind = Literal["document", "journal_entry", "transaction", "invoice", "supplier_invoice", "skattekonto_transaction"]


class RecordLink(TypedDict):
  # What the linked record is to this one, e.g. booked_by, pays, paid_by, underlag, credits.
  relation: str
  # `<kind>:<uuid>` of the linked record; open it with gnubok_get_record.
  record_ref: str
  # Why the link exists, as recorded when it was made; None when not recorded.
  basis: LinkBasis | None
  # What the writer saw (rule, reference, score, pending operation), when recorded.
  evidence: NotRequired[LinkEvidence]
  # How the link is held, when a record can be tied more than one way (pointer, voucher_link, role).
  via: NotRequired[str]
  # The part of the money this link carries (a payment, a share of a verifikat), when the link has one: a JSON number.
  amount: NotRequired[float]
  currency: NotRequired[str]
  date: NotRequired[str]
  # The verifikat a payment or set-off was booked on.
  journal_entry_id: NotRequired[str]
  # suggested_match only: the matcher's confidence, 0 to 1.
  confidence: NotRequired[float]
  # Qualified ids of the link row itself, when it has one an agent can act on.
  invoice_payment_id: NotRequired[str]
  supplier_invoice_payment_id: NotRequired[str]
  settlement_id: NotRequired[str]
  setoff_id: NotRequired[str]
  inbox_item_id: NotRequired[str]
  expense_claim_id: NotRequired[str]


type Row = dict[str, Any]


def _ref(kind: LinkedRecordKind, record_id: str) -> str:
  return f"{kind}:{record_id}"


def _link(relation: str, record_ref: str, basis_row: Mapping[str, Any] | None = None, **extra: Any) -> RecordLink:
  """A link with its recorded basis; an extra without a value is left out."""
  recorded = read_link_basis(basis_row)
  out: Row = {"relation": relation, "record_ref": record_ref, "basis": recorded.basis}
  if recorded.evidence:
    out["evidence"] = recorded.evidence
  out.update({key: value for key, value in extra.items() if value is not None})
  return cast(RecordLink, out)


def _dedupe(links: list[RecordLink]) -> list[RecordLink]:
  """Keep the first link per relation and record (a payment and the pointer it also set name one tie once)."""
  first: dict[tuple[str, str, str], RecordLink] = {}
  for link in links:
    own_id = link.get("invoice_payment_id") or link.get("supplier_invoice_payment_id") or link.get("settlement_id") or ""
    first.setdefault((link["relation"], link["record_ref"], own_id), link)
  return list(first.values())


def _keep_payment_over_pointer(links: list[RecordLink], relation: Literal["pays", "paid_by"]) -> list[RecordLink]:
  """A payment row names the same tie as a bare pointer with more (amount, basis): keep it and drop the pointer."""
  paid = {link["record_ref"] for link in links if link["relation"] == relation and link.get("via") != "pointer"}
  return _dedupe([link for link in links if not (link["relation"] == relation and link.get("via") == "pointer" and link["record_ref"] in paid)])


def _payment_fields(row: Mapping[str, Any]) -> Row:
  return {"amount": row["amount"], "currency": row["currency"], "date": row["payment_date"], "journal_entry_id": row["journal_entry_id"]}


def _paid_by(payments: list[Row], id_field: Literal["invoice_payment_id", "supplier_invoice_payment_id"]) -> list[RecordLink]:
  """The payments of an invoice: each leads to its bank row, else to the verifikat it was booked on."""
  links: list[RecordLink] = []
  for p in payments:
    if p["transaction_id"]:
      target = _ref("transaction", p["transaction_id"])
    elif p["journal_entry_id"]:
      target = _ref("journal_entry", p["journal_entry_id"])
    else:
      continue
    links.append(_link("paid_by", target, p, **_payment_fields(p), **{id_field: p["id"]}))
  return links


def _set_off(kind: LinkedRecordKind, record_id: str, row: Mapping[str, Any]) -> RecordLink:
  return _link(
    "set_off_against",
    _ref(kind, record_id),
    amount=row["amount"],
    currency=row["currency"],
    date=row["setoff_date"],
    journal_entry_id=row["journal_entry_id"],
    setoff_id=row["id"],
  )


class _CompanyReader:
  """Bounded reads of one company's rows. `:c` is the company, `:id` the record asked about."""

  def __init__(self, session: AsyncSession, company_id: UUID | str, record_id: str) -> None:
    self._session = session
    self._params: Row = {"c": str(company_id), "id": record_id, "n": RECORD_LINK_LIMIT}

  async def rows(self, columns: str, table: str, where: str, order: str | None = None, **params: Any) -> list[Row]:
    sql = f"SELECT {columns} FROM {table} WHERE company_id = CAST(:c AS uuid) AND {where}{f' ORDER BY {order}' if order else ''} LIMIT :n"
    return [pg_row(row) for row in (await self._session.execute(text(sql), {**self._params, **params})).mappings()]

  async def points_at(self, columns: str, table: str, column: str, order: str | None = None) -> list[Row]:
    return await self.rows(columns, table, f"{column} = CAST(:id AS uuid)", order)


class TransactionLinkDocument(TypedDict):
  document_id: str
  journal_entry_id: str | None
  pinned_to_transaction: bool


class TransactionLinkInput(TypedDict):
  transaction_id: str
  journal_entry_id: str | None
  invoice_id: str | None
  supplier_invoice_id: str | None
  potential_invoice_id: str | None
  potential_supplier_invoice_id: str | None
  potential_journal_entry_id: str | None
  potential_match_confidence: Any
  documents: Sequence[TransactionLinkDocument]


async def transaction_links(session: AsyncSession, company_id: UUID | str, tx: TransactionLinkInput) -> list[RecordLink]:
  """transactionLinks: a bank row's links, the verifikat that book it (its own pointer, or a share of a
  samlingsverifikat with the amount), the invoices and supplier invoices it pays (each payment with its amount), its
  underlag, and the match the transactions page suggests."""
  read = _CompanyReader(session, company_id, tx["transaction_id"])
  pointer = await read.points_at("link_basis, link_evidence", "transactions", "id") if tx["journal_entry_id"] else []
  voucher_links = await read.points_at(
    "journal_entry_id, allocated_amount, role, link_basis, link_evidence", "transaction_voucher_links", "transaction_id", "created_at"
  )
  payment_columns = "amount, currency, payment_date, journal_entry_id, link_basis, link_evidence"
  payments = await read.points_at(f"id, invoice_id, {payment_columns}", "invoice_payments", "transaction_id", "payment_date")
  supplier_payments = await read.points_at(f"id, supplier_invoice_id, {payment_columns}", "supplier_invoice_payments", "transaction_id", "payment_date")
  document_ids = [d["document_id"] for d in tx["documents"]]
  document_rows = (
    await read.rows("id, link_basis, link_evidence", "document_attachments", "id = ANY(CAST(:ids AS uuid[]))", ids=document_ids) if document_ids else []
  )
  # The documents' own verifikat link basis, by id.
  document_basis = {row["id"]: row for row in document_rows}

  links: list[RecordLink] = []
  if tx["journal_entry_id"]:
    links.append(_link("booked_by", _ref("journal_entry", tx["journal_entry_id"]), pointer[0] if pointer else None, via="pointer"))
  for v in voucher_links:
    via = "bank_line" if v["role"] is None else v["role"]
    links.append(_link("booked_by", _ref("journal_entry", v["journal_entry_id"]), v, via=via, amount=v["allocated_amount"]))
  for p in payments:
    links.append(_link("pays", _ref("invoice", p["invoice_id"]), p, **_payment_fields(p), invoice_payment_id=p["id"]))
  if tx["invoice_id"]:
    links.append(_link("pays", _ref("invoice", tx["invoice_id"]), via="pointer"))
  for p in supplier_payments:
    links.append(_link("pays", _ref("supplier_invoice", p["supplier_invoice_id"]), p, **_payment_fields(p), supplier_invoice_payment_id=p["id"]))
  if tx["supplier_invoice_id"]:
    links.append(_link("pays", _ref("supplier_invoice", tx["supplier_invoice_id"]), via="pointer"))
  for d in tx["documents"]:
    pinned = d["pinned_to_transaction"]
    basis = None if pinned else document_basis.get(d["document_id"])
    links.append(_link("underlag", _ref("document", d["document_id"]), basis, via="pin" if pinned else "verifikat", journal_entry_id=d["journal_entry_id"]))
  confidence = None if tx["potential_match_confidence"] is None else float(tx["potential_match_confidence"])
  suggestions: tuple[tuple[LinkedRecordKind, str | None], ...] = (
    ("invoice", tx["potential_invoice_id"]),
    ("supplier_invoice", tx["potential_supplier_invoice_id"]),
    ("journal_entry", tx["potential_journal_entry_id"]),
  )
  links.extend(_link("suggested_match", _ref(kind, record_id), confidence=confidence) for kind, record_id in suggestions if record_id)
  return _keep_payment_over_pointer(links, "pays")


_PAID_COLUMNS = "id, amount, currency, payment_date, journal_entry_id, transaction_id, link_basis, link_evidence"


async def invoice_links(session: AsyncSession, company_id: UUID | str, invoice_id: str) -> list[RecordLink]:
  """invoiceLinks: a customer invoice's links, the verifikat that booked it, every payment (bank row or verifikat, with
  its amount), bank rows that point at it, the credit note pairing in both directions, the quote it came from, its
  underlag and the files sent with it, and set-offs against a supplier invoice."""
  read = _CompanyReader(session, company_id, invoice_id)
  head = await read.points_at("journal_entry_id, credited_invoice_id, converted_from_id", "invoices", "id")
  payments = await read.points_at(_PAID_COLUMNS, "invoice_payments", "invoice_id", "payment_date")
  bank_rows = await read.points_at("id", "transactions", "invoice_id")
  credit_notes = await read.points_at("id", "invoices", "credited_invoice_id")
  underlag = await read.points_at("document_id", "invoice_underlag", "invoice_id")
  attachments = await read.points_at("document_id", "invoice_attachments", "invoice_id")
  setoffs = await read.rows(
    "id, supplier_invoice_id, amount, currency, setoff_date, journal_entry_id",
    "counterparty_setoffs",
    "invoice_id = CAST(:id AS uuid) AND status = 'booked'",
  )

  h: Row = head[0] if head else {}
  links: list[RecordLink] = []
  if h.get("journal_entry_id"):
    links.append(_link("booked_by", _ref("journal_entry", h["journal_entry_id"])))
  links.extend(_paid_by(payments, "invoice_payment_id"))
  links.extend(_link("paid_by", _ref("transaction", t["id"]), via="pointer") for t in bank_rows)
  if h.get("credited_invoice_id"):
    links.append(_link("credits", _ref("invoice", h["credited_invoice_id"])))
  links.extend(_link("credited_by", _ref("invoice", c["id"])) for c in credit_notes)
  if h.get("converted_from_id"):
    links.append(_link("converted_from", _ref("invoice", h["converted_from_id"])))
  links.extend(_link("underlag", _ref("document", u["document_id"])) for u in underlag)
  links.extend(_link("sent_attachment", _ref("document", a["document_id"])) for a in attachments)
  links.extend(_set_off("supplier_invoice", s["supplier_invoice_id"], s) for s in setoffs)
  return _keep_payment_over_pointer(links, "paid_by")


async def supplier_invoice_links(session: AsyncSession, company_id: UUID | str, supplier_invoice_id: str) -> list[RecordLink]:
  """supplierInvoiceLinks: a supplier invoice's links, the verifikat that registered and paid it, every payment with its
  amount, the bank rows that point at it, its document and the inbox item it came from, the credit note pairing in both
  directions, and set-offs against a customer invoice."""
  read = _CompanyReader(session, company_id, supplier_invoice_id)
  head = await read.points_at(
    "registration_journal_entry_id, payment_journal_entry_id, transaction_id, document_id, credited_invoice_id", "supplier_invoices", "id"
  )
  payments = await read.points_at(_PAID_COLUMNS, "supplier_invoice_payments", "supplier_invoice_id", "payment_date")
  bank_rows = await read.points_at("id", "transactions", "supplier_invoice_id")
  credit_notes = await read.points_at("id", "supplier_invoices", "credited_invoice_id")
  inbox = await read.points_at("id, document_id", "invoice_inbox_items", "created_supplier_invoice_id")
  setoffs = await read.rows(
    "id, invoice_id, amount, currency, setoff_date, journal_entry_id",
    "counterparty_setoffs",
    "supplier_invoice_id = CAST(:id AS uuid) AND status = 'booked'",
  )

  h: Row = head[0] if head else {}
  links: list[RecordLink] = []
  if h.get("registration_journal_entry_id"):
    links.append(_link("booked_by", _ref("journal_entry", h["registration_journal_entry_id"])))
  links.extend(_paid_by(payments, "supplier_invoice_payment_id"))
  if h.get("payment_journal_entry_id"):
    links.append(_link("paid_by", _ref("journal_entry", h["payment_journal_entry_id"]), via="pointer"))
  if h.get("transaction_id"):
    links.append(_link("paid_by", _ref("transaction", h["transaction_id"]), via="pointer"))
  links.extend(_link("paid_by", _ref("transaction", t["id"]), via="pointer") for t in bank_rows)
  if h.get("document_id"):
    links.append(_link("underlag", _ref("document", h["document_id"])))
  for i in inbox:
    source = _ref("document", i["document_id"]) if i["document_id"] else _ref("supplier_invoice", supplier_invoice_id)
    links.append(_link("from_inbox", source, inbox_item_id=i["id"]))
  if h.get("credited_invoice_id"):
    links.append(_link("credits", _ref("supplier_invoice", h["credited_invoice_id"])))
  links.extend(_link("credited_by", _ref("supplier_invoice", c["id"])) for c in credit_notes)
  links.extend(_set_off("invoice", s["invoice_id"], s) for s in setoffs)
  # The payment's verifikat pointer and a payment row on the same verifikat are one tie.
  paid_entries = {_ref("journal_entry", link["journal_entry_id"]) for link in links if link["relation"] == "paid_by" and link.get("journal_entry_id")}
  return _keep_payment_over_pointer(
    [link for link in links if not (link["relation"] == "paid_by" and link.get("via") == "pointer" and link["record_ref"] in paid_entries)], "paid_by"
  )


# The columns of one skattekonto row read in full: Skatteverket's own id (transaktionsidentitet), the dates and text as
# Skatteverket sent them, the amounts, and the verifikat it is linked or suggested to.
SKATTEKONTO_ROW_COLUMNS = (
  "id, transaktionsidentitet, transaktionsdatum, forfallodatum, ranteberakningsdatum, transaktionstext, "
  + "belopp_skatteverket, belopp_kronofogden, status, is_ignored, journal_entry_id, suggested_journal_entry_id, suggested_at, "
  + "source, imported_at, updated_at"
)


class SkattekontoRowRecord(TypedDict):
  skattekonto_transaction_id: str
  transaktionsidentitet: int | None
  transaktionsdatum: str | None
  forfallodatum: str | None
  ranteberakningsdatum: str | None
  transaktionstext: str | None
  belopp_skatteverket: float | None
  belopp_kronofogden: float | None
  status: str | None
  is_ignored: bool
  journal_entry_id: str | None
  suggested_journal_entry_id: str | None
  suggested_at: str | None
  source: str | None
  imported_at: str | None
  updated_at: str | None
  links: list[RecordLink]


async def read_skattekonto_row(session: AsyncSession, company_id: UUID | str, row_id: str) -> SkattekontoRowRecord | None:
  """readSkattekontoRow: one skattekonto row with its links, the verifikat it is linked to (one pointer), the verifikat
  it is suggested to, the other rows that share its verifikat (one AGI line for skatt and avgifter), and, when the event
  was split over several verifikat (api.reconciliation's skattekonto split), the other verifikat of that settlement with
  the amount each holds."""
  read = _CompanyReader(session, company_id, row_id)
  found = await read.points_at(SKATTEKONTO_ROW_COLUMNS, "skattekonto_transactions", "id")
  if not found:
    return None
  row = found[0]
  entry_id, suggested_id = row["journal_entry_id"], row["suggested_journal_entry_id"]

  siblings: list[Row] = []
  members: list[Row] = []
  if entry_id:
    siblings = await read.rows("id", "skattekonto_transactions", "journal_entry_id = CAST(:e AS uuid) AND id <> CAST(:id AS uuid)", e=entry_id)
    settlements = await read.rows(
      "settlement_id", "account_reconciliation_settlements", "journal_entry_id = CAST(:e AS uuid) AND undone_at IS NULL", e=entry_id
    )
    if settlements:
      members = await read.rows(
        "settlement_id, journal_entry_id, amount, link_basis, link_evidence",
        "account_reconciliation_settlements",
        "settlement_id = ANY(CAST(:ids AS uuid[])) AND undone_at IS NULL",
        ids=list(dict.fromkeys(s["settlement_id"] for s in settlements)),
      )

  links: list[RecordLink] = []
  if entry_id:
    links.append(_link("booked_by", _ref("journal_entry", entry_id), via="pointer"))
  for m in members:
    if m["journal_entry_id"] != entry_id:
      links.append(_link("settled_with", _ref("journal_entry", m["journal_entry_id"]), m, amount=m["amount"], settlement_id=m["settlement_id"]))
  links.extend(_link("shares_verifikat", _ref("skattekonto_transaction", s["id"])) for s in siblings)
  if suggested_id and suggested_id != entry_id:
    links.append(_link("suggested_match", _ref("journal_entry", suggested_id)))

  fields = {key: value for key, value in row.items() if key != "id"}
  return cast(SkattekontoRowRecord, {"skattekonto_transaction_id": row["id"], **fields, "links": _dedupe(links)})


class LedgerLinkEntry(TypedDict):
  journal_entry_id: str


class LedgerLinkTransaction(TypedDict):
  transaction_id: str
  journal_entry_id: str | None


class LedgerLinkInboxItem(TypedDict):
  inbox_item_id: str
  created_journal_entry_id: str | None
  created_supplier_invoice_id: str | None
  matched_transaction_id: str | None


class LedgerLinkSupplierInvoice(TypedDict):
  supplier_invoice_id: str


class LedgerLinkExpenseClaim(TypedDict):
  expense_claim_id: str
  journal_entry_id: str | None


class DocumentLedgerLinksInput(TypedDict):
  """The ledger side of what holds a document, as gnubok_get_document_content's links part reads it (documents' port of
  src/lib/documents/read/document-detail.ts)."""

  journal_entry: LedgerLinkEntry | None
  transactions: Sequence[LedgerLinkTransaction]
  inbox_items: Sequence[LedgerLinkInboxItem]
  supplier_invoices: Sequence[LedgerLinkSupplierInvoice]
  expense_claims: Sequence[LedgerLinkExpenseClaim]


def _became(item: LedgerLinkInboxItem) -> str | None:
  """An inbox item is no record_ref kind: the ref is what it became, None when it became nothing yet."""
  if item["created_supplier_invoice_id"]:
    return _ref("supplier_invoice", item["created_supplier_invoice_id"])
  if item["created_journal_entry_id"]:
    return _ref("journal_entry", item["created_journal_entry_id"])
  return _ref("transaction", item["matched_transaction_id"]) if item["matched_transaction_id"] else None


async def document_ledger_links(session: AsyncSession, company_id: UUID | str, document_id: str, part: DocumentLedgerLinksInput) -> list[RecordLink]:
  """documentLedgerLinks: a document's ledger links for everyone, the verifikat it is underlag for (with the basis
  recorded on the link), the bank rows it is pinned to, the supplier invoice and utlägg it is the document of, the inbox
  item it came through (and what that item became), and the customer invoices it is underlag of or was sent with. The
  links part of the shared document read supplies most of them, so the two doors agree."""
  read = _CompanyReader(session, company_id, document_id)
  basis = await read.points_at("link_basis, link_evidence", "document_attachments", "id") if part["journal_entry"] else []
  underlag = await read.points_at("invoice_id", "invoice_underlag", "document_id")
  attachments = await read.points_at("invoice_id", "invoice_attachments", "document_id")

  links: list[RecordLink] = []
  if part["journal_entry"]:
    links.append(_link("supports", _ref("journal_entry", part["journal_entry"]["journal_entry_id"]), basis[0] if basis else None))
  links.extend(_link("pinned_to", _ref("transaction", t["transaction_id"])) for t in part["transactions"])
  links.extend(_link("document_of", _ref("supplier_invoice", s["supplier_invoice_id"])) for s in part["supplier_invoices"])
  links.extend(_link("underlag_of", _ref("invoice", u["invoice_id"])) for u in underlag)
  links.extend(_link("sent_with", _ref("invoice", a["invoice_id"])) for a in attachments)
  links.extend(_link("arrived_as", became, inbox_item_id=i["inbox_item_id"]) for i in part["inbox_items"] if (became := _became(i)))
  links.extend(
    _link("expense_claim", _ref("journal_entry", x["journal_entry_id"]), expense_claim_id=x["expense_claim_id"])
    for x in part["expense_claims"]
    if x["journal_entry_id"]
  )
  return _dedupe(links)


async def verifikat_booked_records(session: AsyncSession, company_id: UUID | str, journal_entry_id: str) -> list[RecordLink]:
  """verifikatBookedRecords: the records a verifikat books, for the journal_entry record, the customer invoice it booked,
  the supplier invoice it registered or paid (a payment row's tie is in the voucher links already), and the skattekonto
  rows linked to it. Without these an agent that opened a verifikat could not hop to the invoice behind it."""
  read = _CompanyReader(session, company_id, journal_entry_id)
  invoices = await read.points_at("id", "invoices", "journal_entry_id")
  registered = await read.points_at("id", "supplier_invoices", "registration_journal_entry_id")
  paid = await read.points_at("id", "supplier_invoices", "payment_journal_entry_id")
  skattekonto = await read.points_at("id", "skattekonto_transactions", "journal_entry_id")
  return [
    *(_link("books", _ref("invoice", r["id"])) for r in invoices),
    *(_link("books", _ref("supplier_invoice", r["id"])) for r in registered),
    *(_link("pays", _ref("supplier_invoice", r["id"]), via="pointer") for r in paid),
    *(_link("books", _ref("skattekonto_transaction", r["id"])) for r in skattekonto),
  ]
