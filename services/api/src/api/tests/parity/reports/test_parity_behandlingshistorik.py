"""The behandlingshistorik's category labels and the words of its PDF against Node
(docs/port/tools/parity/record_reports_behandlingshistorik.py). The words are compared without their order: react-pdf and WeasyPrint
write the same text in another order and break lines and pages elsewhere.

Its events too: audit_row_to_event over rows of every audited table, and whole reports over canned rows from every source, where
Accounted's client answered the same rows. "Accounted" in a sentence is "Fortknox" here."""

import asyncio
import gzip
import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pypdfium2
import pytest
from api.agent.grants.types import parse_grant_policy_version
from api.agent.suggestion_log.approval_door import approval_door_of
from api.arkiv.predicates import PREDICATE_LABELS
from api.common.js_collation import root_collation_key
from api.reports import behandlingshistorik as bh
from api.reports import behandlingshistorik_labels as labels
from api.reports.behandlingshistorik_audit import NormaliseContext, audit_row_to_event
from api.reports.behandlingshistorik_imports import with_repair_outcome
from api.reports.behandlingshistorik_pdf import pdf_text, render_behandlingshistorik_pdf
from api.reports.behandlingshistorik_types import BEHANDLINGSHISTORIK_CATEGORIES, BEHANDLINGSHISTORIK_CATEGORY_LABELS
from api.reports.behandlingshistorik_values import format_actor_label, to_ms

HYPHEN = "\ufffe"
"""What pypdfium2 reads where react-pdf hyphenated a word at the end of a line."""


def printed_pages(report: dict[str, Any]) -> list[list[str]]:
  document = pypdfium2.PdfDocument(asyncio.run(render_behandlingshistorik_pdf(report)))
  return [page.get_textpage().get_text_range().split() for page in document]


def recorded_pages(result: list[list[str]]) -> list[list[str]]:
  return [[word.replace(HYPHEN, "") for word in page] for page in result]


def words(pages: list[list[str]]) -> Counter[str]:
  return Counter(word for page in pages for word in page)


def test_the_category_labels(parity_fixture: Any) -> None:
  [case] = parity_fixture("reports/behandlingshistorik_labels.expected.json.gz").cases
  assert [[c, BEHANDLINGSHISTORIK_CATEGORY_LABELS[c]] for c in BEHANDLINGSHISTORIK_CATEGORIES] == case.result


def test_pdf_text(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(pdf_text, parity_fixture("reports/behandlingshistorik_printed.expected.json.gz"))


@pytest.mark.parametrize("index", range(4))
def test_the_pdf_prints_the_same_words(parity_fixture: Any, index: int) -> None:
  case = parity_fixture("reports/behandlingshistorik_pdf.expected.json.gz").cases[index]
  ours, theirs = printed_pages(case.args[0]), recorded_pages(case.result)
  assert (len(ours), words(ours)) == (len(theirs), words(theirs))


def test_a_long_report_prints_every_row_the_same(parity_fixture: Any) -> None:
  """The pages break elsewhere, so what repeats on each (header, table head, footer) is compared once."""
  case = parity_fixture("reports/behandlingshistorik_pdf.expected.json.gz").cases[4]
  ours, theirs = printed_pages(case.args[0]), recorded_pages(case.result)
  assert set(words(ours)) == set(words(theirs)) | {str(len(ours))}
  rows = {f"A{n}" for n in range(220)} | {"Rad", "bokförd", "Bank"}
  assert {w: n for w, n in words(ours).items() if w in rows} == {w: n for w, n in words(theirs).items() if w in rows}
  assert words(ours)["Rad"] == 220


# ── the events and the report ───────────────────────────────────────────


def recorded(name: str) -> list[dict[str, Any]]:
  """The cases with their numbers as the sources give them, int and float: the rows are JSON, not money."""
  raw = gzip.decompress((Path(__file__).parent / f"behandlingshistorik_{name}.expected.json.gz").read_bytes()).decode()
  return json.loads(raw)["cases"]


def rebranded(result: Any) -> Any:
  return json.loads(json.dumps(result, ensure_ascii=False).replace("Accounted", "Fortknox"))


def by_id(rows: list[dict[str, Any]]) -> dict[str, Any]:
  return {row["id"]: row for row in rows}


def test_the_audited_tables_the_global_actions_and_the_predicate_labels() -> None:
  [case] = recorded("constants")
  tables = {"tables": list(labels.AUDITED_TABLES), "globalTables": list(labels.GLOBAL_AUDITED_TABLES), "globalActions": list(labels.GLOBAL_ACTIONS)}
  assert {**tables, "predicates": PREDICATE_LABELS} == case["result"]


def test_the_event_of_every_audit_row() -> None:
  cases = recorded("events")
  codes: set[str] = set()
  for case in cases:
    row, linked, entries = case["args"]
    at = {"entry-1": [to_ms("2026-03-10T10:00:00Z")]}
    ctx = NormaliseContext(rattelse_metadata_at=at, entry_by_id=by_id(entries), linked_entry_by_id=by_id(linked))
    event = audit_row_to_event(row, ctx)
    ours = event and {**event, "label": format_actor_label(event["actor"], {"user-1": "anna"})}
    assert ours == rebranded(case["result"]), row
    codes |= {ours["code"]} if ours else set()
  assert len(codes) > 100


async def _report(year: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Any:
  """generate_behandlingshistorik with every read answered by the year's rows."""
  repo = bh.BehandlingshistorikRepository
  reads = {
    "linked_entries": by_id(year["linked"]),
    "migration_resets": year["resets"],
    "sie_imports": [with_repair_outcome(row) for row in year["sie_imports"]],
    "bank_file_imports": year["bank_file_imports"],
    "global_audit_rows": year["global_audit"],
    "company_facts": year["facts"],
    "arkiv_activities": year["activities"],
    "collection_cases": year["collection_cases"],
    "collection_decisions": year["collection_decisions"],
    "operation_sponsors": {row["id"]: row["user_id"] for row in year["sponsors"]},
  }
  for name, answer in reads.items():
    monkeypatch.setattr(repo, name, AsyncMock(return_value=answer))
  period = {"id": "period-1", "name": "RÅ 2026", "period_start": "2026-01-01", "period_end": "2026-12-31"}
  monkeypatch.setattr(bh.ReportRepository, "fiscal_period", AsyncMock(return_value=period))
  company = {"company_name": "Å & Ö AB", "org_number": "556677-8899"}
  monkeypatch.setattr(bh.ReportRepository, "company_settings", AsyncMock(return_value=company))
  ledger = {"entries": year["entries"], "audit": year["audit"], "audit_outside": [], "rattelse": year["rattelse"]}
  monkeypatch.setattr(bh, "behandlingshistorik_sources", AsyncMock(return_value=ledger))
  monkeypatch.setattr(bh, "behandlingshistorik_decisions", AsyncMock(return_value=year["decisions"]))
  releases = [{**row, "first_seen_at": datetime.fromisoformat(row["first_seen_at"])} for row in year["releases"]]
  monkeypatch.setattr(bh, "fetch_app_releases", AsyncMock(return_value=releases))

  async def resolve(_session: Any, ids: list[str], _company_id: str) -> dict[str, str]:
    return {id_: f"{id_}@example.se" for id_ in ids if id_ != "user-2"}

  monkeypatch.setattr(bh, "resolve_user_labels_from_profiles", resolve)
  params = year["params"]
  return await bh.generate_behandlingshistorik(
    AsyncMock(),
    "company-1",
    period_id="period-1",
    from_date=params.get("fromDate"),
    to_date=params.get("toDate"),
    categories=params.get("categories"),
    app_version="abc1234",
    now=datetime.fromisoformat("2026-08-21T12:00:00Z"),
  )


@pytest.mark.asyncio
async def test_the_report_of_a_year_from_every_source(monkeypatch: pytest.MonkeyPatch) -> None:
  codes: set[str] = set()
  for case in recorded("reports"):
    ours, theirs = await _report(case["args"][0], monkeypatch), rebranded(case["result"])
    for event, expected in zip(ours["events"], theirs["events"], strict=False):
      assert event == expected
    assert {**ours, "category_filter": ours["category_filter"]} == {"category_filter": None, **theirs}
    codes |= {event["code"] for event in ours["events"]}
  assert {"decision.batch", "sie_import.removed", "sie_import.repair_stopped", "account.created.bulk", "period.reopened"} <= codes


def test_the_rows_of_the_exported_sheets() -> None:
  for case in recorded("sheets"):
    ours = [
      {"name": s["name"], "headers": [c["header"] for c in s["columns"]], "rows": [s["map_row"](row) for row in s["rows"]]}
      for s in bh.behandlingshistorik_sheet_specs(case["args"][0])
    ]
    assert ours == rebranded(case["result"])


def test_the_policy_versions_of_a_grant_and_of_an_approval_door() -> None:
  for case in recorded("versions"):
    grant = parse_grant_policy_version(case["args"][0])
    ours = [{"grantId": grant.grant_id, "grantVersion": grant.grant_version} if grant else None, approval_door_of(case["args"][0])]
    assert ours == case["result"], case["args"]


def test_ids_sort_as_locale_compare_sorts_them() -> None:
  for case in recorded("collation"):
    assert sorted(case["args"][0], key=root_collation_key) == case["result"]
