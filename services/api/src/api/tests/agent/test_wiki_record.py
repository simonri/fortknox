"""The wiki's record page and its two reads: ports of src/lib/agent-context/__tests__/{wiki-record,wiki-load}.test.ts."""

import json
from typing import Any, cast
from uuid import UUID

import pytest
from api.agent.context import wiki_load
from api.agent.context.wiki_load import AgentContext, WikiRecord, load_agent_context, load_wiki_record
from api.agent.context.wiki_record import (
  WIKI_RECORD_KINDS,
  describe_record,
  is_record_id,
  is_wiki_record_kind,
  linked_record_href,
  native_record_href,
  parse_record_ref,
)
from api.agent.tools.registry import AgentToolRegistry
from api.agent.tools.types import AgentActorContext, AgentTool
from api.api_keys.scope_catalog import DEFAULT_OAUTH_SCOPES
from api.tests.agent.conftest import Calls
from sqlalchemy.ext.asyncio import AsyncSession

JE = "11111111-1111-4111-8111-111111111111"
DOC = "22222222-2222-4222-8222-222222222222"
DOC2 = "22222222-2222-4222-8222-333333333333"
TX = "33333333-3333-4333-8333-333333333333"
INV = "44444444-4444-4444-8444-444444444444"
OP = "55555555-5555-4555-8555-555555555555"
AGR = "66666666-6666-4666-8666-666666666666"
PARTY = "77777777-7777-4777-8777-777777777777"


def link(relation: str, kind: str, record_id: str | None, href: str | None, **over: Any) -> dict[str, Any]:
  return {"relation": relation, "target_kind": kind, "target_id": record_id, "label": None, "basis": None, "href": href, "duplicate": False, **over}


class TestKindsAndRefs:
  def test_opens_what_get_record_opens(self) -> None:
    assert WIKI_RECORD_KINDS == ("document", "journal_entry", "agreement", "party", "fact")
    assert not is_wiki_record_kind("invoice")
    assert is_record_id(JE)
    assert not is_record_id("x")
    assert not is_record_id(f"{JE}\n")

  def test_parses_a_record_ref_and_refuses_anything_else(self) -> None:
    assert parse_record_ref(f"document:{DOC}") == ("document", DOC)
    assert parse_record_ref(f"skattekonto_transaction:{TX}") == ("skattekonto_transaction", TX)
    assert [parse_record_ref(ref) for ref in ("document:nope", DOC, f":{DOC}", f"Document:{DOC}", None)] == [None] * 5

  def test_opens_a_linked_record_on_its_wiki_page_else_on_its_page_in_the_app(self) -> None:
    assert linked_record_href("document", DOC) == f"/wiki/document/{DOC}"
    assert linked_record_href("transaction", TX) == f"/transactions?highlight={TX}"
    assert linked_record_href("invoice", INV) == f"/invoices/{INV}"
    assert linked_record_href("supplier_invoice", INV) == f"/supplier-invoices/{INV}"
    assert linked_record_href("skattekonto_transaction", TX) == "/skattekonto"
    assert linked_record_href("ledger_settlement", INV) is None
    assert linked_record_href("invoice", "x") is None
    assert native_record_href("journal_entry", JE) == f"/bookkeeping/{JE}"
    assert native_record_href("document", DOC) == f"/api/documents/{DOC}/inline"
    assert native_record_href("agreement", AGR) == f"/arkiv/avtal/{AGR}"
    assert native_record_href("party", PARTY) is None


class TestJournalEntry:
  ANSWER: dict[str, Any] = {
    "journal_entry": {
      "journal_entry_id": JE,
      "voucher": "A12",
      "entry_date": "2026-10-28",
      "description": "Internet oktober",
      "documents": [
        {"document_id": DOC, "file_name": "faktura.pdf", "duplicate_of": None},
        {"document_id": DOC2, "file_name": "faktura (1).pdf", "duplicate_of": f"document:{DOC}"},
      ],
      "decision": {
        "decided_at": "2026-10-29T08:00:00Z",
        "outcome": "accepted",
        "decided_by": {"actor_type": "user"},
        "proposed_by": {"pending_operation_id": OP, "actor_type": "api_key", "label": "Claude", "model": "claude-x"},
        "agent_reason": "Samma leverantör som förra månaden.",
      },
      "links": [
        {"kind": "bank_transaction", "transaction_id": TX, "via": "pointer", "basis": "user_confirmed"},
        {"kind": "document", "document_id": DOC, "basis": "agent_proposed_user_approved"},
        {"kind": "invoice_payment", "invoice_payment_id": OP, "invoice_id": INV, "basis": None},
        {"kind": "ledger_settlement", "settlement_id": OP, "basis": "system_derived"},
        {"kind": "something_new", "id": OP},
      ],
    }
  }

  def test_titles_the_page_with_the_voucher_and_lists_its_fields_from_the_books(self) -> None:
    view = describe_record("journal_entry", JE, self.ANSWER)
    assert (view["title"], view["record_ref"], view["native_href"]) == ("A12", f"journal_entry:{JE}", f"/bookkeeping/{JE}")
    assert view["fields"] == [
      {"label": "voucher", "value": "A12", "source": "ledger"},
      {"label": "entry_date", "value": "2026-10-28", "source": "ledger"},
      {"label": "description", "value": "Internet oktober", "source": "ledger"},
    ]

  def test_lists_every_link_once_with_its_basis_and_where_it_opens(self) -> None:
    assert describe_record("journal_entry", JE, self.ANSWER)["links"] == [
      link("underlag", "document", DOC, f"/wiki/document/{DOC}", label="faktura.pdf", basis="agent_proposed_user_approved"),
      link("underlag", "document", DOC2, f"/wiki/document/{DOC2}", label="faktura (1).pdf", duplicate=True),
      link("bank_row", "transaction", TX, f"/transactions?highlight={TX}", basis="user_confirmed"),
      link("invoice_payment", "invoice", INV, f"/invoices/{INV}"),
      link("settlement", "ledger_settlement", None, None, basis="system_derived"),
    ]

  def test_names_who_kept_it_current_from_the_decision_get_record_returns(self) -> None:
    assert describe_record("journal_entry", JE, self.ANSWER)["maintainer"] == {
      "decided_at": "2026-10-29T08:00:00Z",
      "outcome": "accepted",
      "decided_by": {"actor_type": "user", "label": None},
      "proposed_by": {"actor_type": "api_key", "label": "Claude", "model": "claude-x", "pending_operation_id": OP},
      "agent_reason": "Samma leverantör som förra månaden.",
    }

  def test_has_no_maintainer_when_nothing_recorded_a_decision_and_says_when_links_could_not_be_read(self) -> None:
    plain = describe_record("journal_entry", JE, {"journal_entry": {"voucher": "A1", "documents": [], "links_unavailable": True}})
    assert (plain["maintainer"], plain["links"], plain["links_unavailable"]) == (None, [], True)

  def test_reads_links_written_as_record_refs(self) -> None:
    links = [{"relation": "pays", "record_ref": f"supplier_invoice:{INV}", "basis": "rule_ocr_reference"}]
    books = [{"relation": "books", "record_ref": f"invoice:{INV}"}]
    view = describe_record("journal_entry", JE, {"journal_entry": {"voucher": "A1", "documents": [], "links": links, "books": books}})
    assert view["links"] == [
      link("pays", "supplier_invoice", INV, f"/supplier-invoices/{INV}", basis="rule_ocr_reference"),
      link("books", "invoice", INV, f"/invoices/{INV}"),
    ]


class TestTheOtherKinds:
  def test_reads_a_document_with_the_verifikat_it_sits_on_and_its_brain_links(self) -> None:
    document = {
      "file_name": "hyresavtal.pdf",
      "created_at": "2026-01-02T10:00:00Z",
      "doc_type": "agreement",
      "admission_state": "admitted",
      "page_count": 4,
      "journal_entry_id": JE,
      "links": [{"link_id": "l1", "record_ref": f"party:{PARTY}", "basis": "rule_counterparty"}],
      "agreement_ref": f"agreement:{AGR}",
    }
    view = describe_record("document", DOC, {"document": document})
    assert (view["title"], view["native_href"]) == ("hyresavtal.pdf", f"/api/documents/{DOC}/inline")
    assert [(field["label"], field["value"]) for field in view["fields"]] == [
      ("doc_type", "agreement"),
      ("received", "2026-01-02T10:00:00Z"),
      ("page_count", "4"),
      ("admission_state", "admitted"),
    ]
    assert view["links"] == [
      link("verifikat", "journal_entry", JE, f"/wiki/journal_entry/{JE}"),
      link("linked", "party", PARTY, f"/wiki/party/{PARTY}", basis="rule_counterparty"),
      link("agreement", "agreement", AGR, f"/wiki/agreement/{AGR}"),
    ]

  def test_reads_an_agreement_with_its_counterparty_and_source_document(self) -> None:
    agreement = {
      "title": "Hyresavtal",
      "kind": "lease",
      "status": "active",
      "counterparty": {"party_ref": f"party:{PARTY}", "name": "Fastighets AB"},
      "starts_on": "2026-01-01",
      "ends_on": None,
      "amount": 12000,
      "currency": "SEK",
      "source_document_ref": f"document:{DOC}",
    }
    view = describe_record("agreement", AGR, {"agreement": agreement})
    assert view["title"] == "Hyresavtal"
    assert {"label": "amount", "value": "12000 SEK", "source": "archive"} in view["fields"]
    assert [(found["relation"], found["target_kind"], found["label"]) for found in view["links"]] == [
      ("counterparty", "party", "Fastighets AB"),
      ("source_document", "document", None),
    ]

  def test_reads_a_party_and_a_fact(self) -> None:
    party = {"display_name": "", "legal_name": "Lev AB", "org_number": "556000-0000", "documents": [{"record_ref": f"document:{DOC}", "title": "Avtal"}]}
    view = describe_record("party", PARTY, {"party": {**party, "agreements": [{"record_ref": f"agreement:{AGR}"}]}})
    assert view["title"] == "Lev AB"
    assert [(found["relation"], found["label"]) for found in view["links"]] == [("document", "Avtal"), ("agreement", None)]

    fact = {"predicate": "rent", "value": {"amount": 100}, "subject_ref": f"party:{PARTY}", "source_document_id": DOC, "status": "active"}
    view = describe_record("fact", OP, {"fact": fact})
    assert (view["title"], view["fields"][1]["value"]) == ("rent", '{"amount":100}')
    assert [(found["relation"], found["target_kind"]) for found in view["links"]] == [("linked", "party"), ("source_document", "document")]

  def test_raises_when_the_answer_is_for_another_kind(self) -> None:
    with pytest.raises(ValueError, match="answered no document"):
      describe_record("document", DOC, {"journal_entry": {}})


SESSION = cast(AsyncSession, object())
COMPANY, USER = UUID(OP), UUID(TX)


class Coded(Exception):
  def __init__(self, code: str) -> None:
    super().__init__(code)
    self.code = code


@pytest.mark.asyncio
class TestTheReads:
  @pytest.fixture(autouse=True)
  def registry(self, monkeypatch: pytest.MonkeyPatch) -> AgentToolRegistry:
    registry = AgentToolRegistry()
    monkeypatch.setattr(wiki_load, "agent_tool_registry", registry)
    monkeypatch.setattr(wiki_load, "is_arkiv_brain_enabled", lambda _company_id: False)
    return registry

  def installed(self, registry: AgentToolRegistry, name: str, answer: Any) -> Calls:
    execute = Calls(answer)
    registry.register(AgentTool(name, "", {}, execute))
    return execute

  async def test_runs_the_briefing_tool_with_the_connector_default_scopes_and_describes_its_answer(
    self, registry: AgentToolRegistry, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    briefing = {"company": {"company_id": "c1", "name": "Bolaget"}, "memory": [], "atoms": []}
    execute = self.installed(registry, "gnubok_get_agent_briefing", briefing)
    describe = Calls()
    monkeypatch.setattr(wiki_load, "describe_context_window", lambda *args: describe.seen.append((args, {})) or {"sections": []})
    result = await load_agent_context(SESSION, COMPANY, USER)
    assert result == AgentContext({"sections": []}, json.dumps(briefing, indent=2), "default_connector")
    assert describe.seen == [((briefing, 60_000), {})]
    actor = AgentActorContext("user", str(USER))
    assert execute.seen == [(({"__keyScopes": list(DEFAULT_OAUTH_SCOPES)}, COMPANY, USER, SESSION, actor), {})]

  async def test_neither_read_has_its_tool_where_no_integration_registered_it(self) -> None:
    assert await load_agent_context(SESSION, COMPANY, USER) is None
    assert await load_wiki_record(SESSION, COMPANY, USER, "document", DOC) == "unavailable"

  async def test_lets_a_failed_briefing_raise(self, registry: AgentToolRegistry) -> None:
    self.installed(registry, "gnubok_get_agent_briefing", RuntimeError("db down"))
    with pytest.raises(RuntimeError, match="db down"):
      await load_agent_context(SESSION, COMPANY, USER)

  async def test_runs_get_record_on_the_record_ref_and_describes_the_answer(self, registry: AgentToolRegistry) -> None:
    answer = {"record_ref": f"journal_entry:{JE}", "kind": "journal_entry", "journal_entry": {"voucher": "A1", "documents": [{}]}}
    execute = self.installed(registry, "gnubok_get_record", answer)
    result = await load_wiki_record(SESSION, COMPANY, USER, "journal_entry", JE)
    assert isinstance(result, WikiRecord)
    assert (result.record["title"], result.text) == ("A1", json.dumps(answer, indent=2))
    assert execute.seen[0][0] == ({"record_ref": f"journal_entry:{JE}"}, COMPANY, USER, SESSION, AgentActorContext("user", str(USER)))

  async def test_a_brain_kind_outside_the_rollout_is_not_enabled_without_calling_the_tool(self, registry: AgentToolRegistry) -> None:
    execute = self.installed(registry, "gnubok_get_record", {})
    assert await load_wiki_record(SESSION, COMPANY, USER, "agreement", AGR) == "not_enabled"
    assert execute.seen == []

  async def test_opens_a_brain_kind_inside_the_rollout(self, registry: AgentToolRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wiki_load, "is_arkiv_brain_enabled", lambda _company_id: True)
    self.installed(registry, "gnubok_get_record", {"party": {"display_name": "Leverantör AB", "documents": [], "agreements": []}})
    result = await load_wiki_record(SESSION, COMPANY, USER, "party", PARTY)
    assert isinstance(result, WikiRecord)
    assert result.record["title"] == "Leverantör AB"

  async def test_maps_the_tools_refusals_and_lets_anything_else_raise(self, registry: AgentToolRegistry) -> None:
    execute = self.installed(registry, "gnubok_get_record", Coded("NOT_FOUND"))
    assert await load_wiki_record(SESSION, COMPANY, USER, "document", DOC) == "not_found"
    execute.result = Coded("ARKIV_NOT_ENABLED")
    assert await load_wiki_record(SESSION, COMPANY, USER, "document", DOC) == "not_enabled"
    execute.result = Coded("OTHER")
    with pytest.raises(Coded, match="OTHER"):
      await load_wiki_record(SESSION, COMPANY, USER, "document", DOC)
