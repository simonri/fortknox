"""The map (port of src/lib/arkiv/map.ts): a few kilobytes an agent reads before it searches, so it knows what the archive
holds, what the company is, what runs and what waits, and where to go for more. Constant in size, never the data itself:
every entry is a ref to open. The same shape feeds the briefing."""

import math
from collections.abc import Mapping
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.arkiv import repository
from api.arkiv.documents.title import document_date, document_title
from api.arkiv.graph.build import GROUP_LABELS, document_group
from api.arkiv.numbers import json_ready
from api.arkiv.predicates import predicate_def
from api.common.db_error import db_error
from api.common.js_error import is_number, js_slice
from api.common.zod import js_length
from api.documents.extract.fields import js_number_of
from api.documents.repository import Fetched


class MapCompany(TypedDict):
  name: str
  org_number: str | None
  record_ref: str


class MapDocument(TypedDict):
  record_ref: str
  title: str
  file_name: str
  type: str | None
  date: str | None


class MapDocuments(TypedDict):
  total: int
  by_group: dict[str, int]
  latest: list[MapDocument]


class MapAgreement(TypedDict):
  record_ref: str
  title: str
  kind: str
  counterparty: str | None
  amount: float | None
  period: str | None
  ends_on: str | None
  next_payment: str | None


class MapFact(TypedDict):
  predicate: str
  label: str
  value: str
  valid_from: str | None


class MapWaiting(TypedDict):
  questions: int
  findings: int


class ArkivMap(TypedDict):
  company: MapCompany
  documents: MapDocuments
  agreements: list[MapAgreement]
  company_facts: list[MapFact]
  waiting: MapWaiting
  how_to: list[str]


LATEST = 10
AGREEMENTS = 12
FACT_PREDICATES = (
  "legal_name",
  "org_number",
  "registered_office",
  "fiscal_year",
  "share_capital",
  "share_count",
  "board",
  "signatories_rule",
  "auditor",
  "f_skatt",
  "vat_registered",
  "vat_period",
  "vat_method",
  "employer_registered",
  "business_description",
  "sni_codes",
  "beneficial_owners",
  "accounting_method",
  "employee_count",
  "employee_range_registry",
  "bank_connection",
  "revenue_12m",
  "monthly_salary_cost",
  "loan_balance",
  "top_counterparty",
  "monthly_cost_baseline",
)
"""The registrations first, then what the registers and the ledger say (api.arkiv.facts.derive_company)."""
MANY_CAP = 12
"""A predicate with many live values lists its biggest ones, so the map stays a few kilobytes."""

RAW_HOW_TO = (
  "Gather: gnubok_list_records lists every document of a type or upload period, complete and paginated; duplicate_of marks a later copy of the same text.",
  "Find: gnubok_search_records finds pages by their words and returns record_refs with the page.",
  "Read: gnubok_read_document returns the text, up to 20 pages per call; gnubok_get_source one page with a link to the file.",
  "Ask: gnubok_ask_document answers one question about one document with page and a verified quote.",
  "Answer only from text you read, citing file and page. Nothing here is pre-extracted: dates and amounts are in the text.",
)
BRAIN_HOW_TO = (
  "Find: gnubok_search_records (document text, agreements, facts) returns record_refs.",
  "Open: gnubok_get_record on a record_ref; gnubok_get_source for the full text of a page; gnubok_get_record_links for what it is tied to.",
  "Ask: gnubok_ask_document answers one question from the document text with page and quote; nothing is pre-extracted for it.",
  "Time: gnubok_get_fact_history shows when a value held and when it was believed.",
  "Write: only gnubok_propose_fact, which a person approves.",
)


def _rows(fetched: Fetched) -> list[dict[str, Any]]:
  if fetched.error is not None:
    raise db_error(fetched.error, "map read failed")
  return fetched.rows


def _magnitude(value: Any) -> float:
  """The size of a many-valued fact: its typical month or its flow."""
  if not isinstance(value, dict):
    return 0
  size = value["median"] if value.get("median") is not None else value.get("flow")
  n = js_number_of(size) if isinstance(size, str) or is_number(size) else 0.0
  return n if math.isfinite(n) else 0


def _company_facts(facts: list[dict[str, Any]]) -> list[MapFact]:
  out: list[MapFact] = []
  for predicate in FACT_PREDICATES:
    definition = predicate_def(predicate)
    rows = [f for f in facts if f["predicate"] == predicate]
    many = definition is not None and not definition.single_valued
    shown = sorted(rows, key=lambda f: -_magnitude(f["value"]))[:MANY_CAP] if many else rows[:1]
    for f in shown:
      text = f["value_text"]
      out.append(
        {
          "predicate": predicate,
          "label": definition.label if definition else predicate,
          "value": f"{js_slice(text, 199)}…" if js_length(text) > 200 else text,
          "valid_from": f["valid_from"],
        }
      )
  return out


async def build_arkiv_map(session: AsyncSession, company_id: UUID | str, *, brain: bool = True) -> ArkivMap:
  """`brain=False` (every company outside ARKIV_BRAIN_COMPANY_IDS) draws the raw map only: the company, the documents by group
  and the latest ones by file name and type. No agreements, facts or findings, and no title or date read out of a document by
  a model: an agent starts from what is archived, then reads the text."""
  company = _rows(await repository.company_identity(session, company_id))
  counts = _rows(await repository.admitted_type_counts(session, company_id))
  latest = _rows(await repository.latest_admitted(session, company_id, LATEST))
  agreements: list[dict[str, Any]] = []
  facts: list[dict[str, Any]] = []
  waiting: MapWaiting = {"questions": 0, "findings": 0}
  payloads: Mapping[Any, Any] = {}
  if brain:
    agreements = _rows(await repository.running_agreements(session, company_id, AGREEMENTS))
    facts = _rows(await repository.live_facts(session, company_id, "company", str(company_id), None))
    waits = _rows(await repository.waiting_counts(session, company_id))[0]
    waiting = {"questions": waits["questions"], "findings": waits["findings"]}
    payloads = {e["document_id"]: e["payload"] for e in _rows(await repository.current_payloads(session, [d["id"] for d in latest]))}

  by_group = dict.fromkeys(GROUP_LABELS, 0)
  for row in counts:
    by_group[document_group(row["doc_type"])] += row["n"]
  own = company[0] if company else {"name": "", "org_number": None}
  # The registration certificate settles the organisation number when the company row never got one.
  registered = next((f["value_text"] for f in facts if f["predicate"] == "org_number"), None)
  return {
    "company": {
      "name": own["name"],
      "org_number": registered if own["org_number"] is None else own["org_number"],
      "record_ref": f"company:{company_id}",
    },
    "documents": {
      "total": sum(by_group.values()),
      "by_group": by_group,
      "latest": [
        {
          "record_ref": f"document:{d['id']}",
          "title": document_title(doc_type=d["doc_type"], file_name=d["file_name"], payload=payloads.get(d["id"])),
          "file_name": d["file_name"],
          "type": d["doc_type"],
          "date": document_date(d["doc_type"], payloads.get(d["id"])) or d["created_at"][:10],
        }
        for d in latest
      ],
    },
    "agreements": [
      {
        "record_ref": f"agreement:{a['id']}",
        "title": a["title"],
        "kind": a["kind"],
        "counterparty": a["counterparty_name"],
        "amount": json_ready(a["amount"]),
        "period": a["period"],
        "ends_on": a["ends_on"],
        "next_payment": a["next_payment"],
      }
      for a in agreements
    ],
    "company_facts": _company_facts(facts),
    "waiting": waiting,
    "how_to": list(BRAIN_HOW_TO if brain else RAW_HOW_TO),
  }
