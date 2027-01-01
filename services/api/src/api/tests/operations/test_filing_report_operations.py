"""The filing report operations run their services (lib/operations/filing-reports.ts): what each answers fits its output, ids are
qualified, an enskild firma owner's personnummer is masked, and the audit trail's snapshots are for owners and admins. Accounted tests
them through its v1 doors (public_api.api.06 and .14); what each operation says of itself and accepts is pinned to Accounted in
tests/parity/agent/test_parity_agent_api08_part1.py."""

import json
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.api_keys.scope_catalog import TOOL_SCOPE_MAP
from api.common.logger import create_logger
from api.common.zod import parse, zod_output
from api.operations import filing_reports
from api.operations.filing_reports import FILING_REPORT_OPERATIONS
from api.operations.types import Operation, OperationContext, OperationOutcome
from api.tests.reports.conftest import Books, books
from sqlalchemy import text

pytestmark = pytest.mark.asyncio
__all__ = ["books"]

OWNER = "19800101-1234"
OF_A_PERIOD = [op for op in FILING_REPORT_OPERATIONS if op.id not in ("audit-trail.list", "reports.periodisk-sammanstallning")]
AXES = {"dim_a": "1", "dim_b": "6"}


async def run(books: Books, operation: Operation, **body: Any) -> OperationOutcome:
  """As a door runs it: the input parsed, then the operation."""
  ctx = OperationContext(session=books.session, company_id=books.company_id, user_id=books.user_id, log=create_logger("test"))
  return await operation.run(ctx, zod_output(parse(operation.input, body)), dry_run=False)


def body_of(operation: Operation, period_id: Any) -> dict[str, Any]:
  return {"period_id": str(period_id), **(AXES if "cross" in operation.id else {})}


def sent(value: Any) -> Any:
  """The answer as a door sends it."""
  return json.loads(json.dumps(value, default=lambda item: float(item) if isinstance(item, Decimal) else str(item)))


async def answer(books: Books, operation: Operation, **body: Any) -> dict[str, Any]:
  outcome = await run(books, operation, **body)
  assert outcome.ok, (outcome.code, outcome.details)
  data = sent(outcome.data)
  parse(operation.output, data)
  return data


@pytest_asyncio.fixture(autouse=True)
async def year(books: Books) -> None:
  await books.verifikat("2026-03-02", ("1930", 1000, 0), ("3001", 0, 1000), dimensions={"1": "NORR", "6": "WEB"})
  await books.verifikat("2026-04-02", ("5010", 200, 0), ("1930", 0, 200), dimensions={"6": "WEB"})


@pytest.mark.parametrize("operation", OF_A_PERIOD, ids=lambda operation: operation.id)
async def test_a_period_that_is_not_the_companys(books: Books, operation: Operation) -> None:
  entity = {"reports.ne-bilaga": "enskild_firma", "reports.ink3": "ideell_forening"}.get(operation.id, "aktiebolag")
  await books.settings(entity_type=entity)
  outcome = await run(books, operation, **body_of(operation, uuid4()))
  assert (outcome.ok, outcome.code) == (False, "FISCAL_PERIOD_NOT_FOUND")


async def test_ink2_names_the_path_of_its_file(books: Books) -> None:
  await books.settings(entity_type="aktiebolag")
  data = await answer(books, filing_reports.REPORTS_INK2, period_id=str(books.period_id))
  assert data["fiscalYear"]["fiscal_period_id"] == str(books.period_id)
  assert "id" not in data["fiscalYear"]
  assert data["sru_file"] == {
    "download": f"/api/v1/companies/{books.company_id}/reports/ink2/sru?period_id={books.period_id}",
    "content_type": "application/zip",
    "files": ["INFO.SRU", "BLANKETTER.SRU"],
  }
  refused = await run(books, filing_reports.REPORTS_NE_BILAGA, period_id=str(books.period_id))
  assert refused.code == "TAX_DECL_NE_WRONG_LEGAL_FORM"


async def test_the_ne_bilaga_masks_the_owner(books: Books) -> None:
  await books.settings(entity_type="enskild_firma", org_number=OWNER, company_name=f"Anna {OWNER}")
  data = await answer(books, filing_reports.REPORTS_NE_BILAGA, period_id=str(books.period_id))
  assert data["companyInfo"]["orgNumber"] == "19800101-XXXX"
  assert data["companyInfo"]["companyName"] == "Anna 19800101-XXXX"
  assert "1234" not in json.dumps(data["companyInfo"])
  assert data["fiscalYear"]["fiscal_period_id"] == str(books.period_id)
  assert data["sru_file"]["download"].endswith(f"/reports/ne-bilaga/sru?period_id={books.period_id}")


async def test_the_ink3_underlag(books: Books) -> None:
  await books.settings(entity_type="ideell_forening")
  data = await answer(books, filing_reports.REPORTS_INK3, period_id=str(books.period_id))
  assert (data["fiscalYear"]["fiscal_period_id"], data["beskattningsperiod"]) == (str(books.period_id), "2026P4")


async def test_the_periodisk_sammanstallning(books: Books) -> None:
  data = await answer(books, filing_reports.REPORTS_PERIODISK_SAMMANSTALLNING, period_type="quarterly", year="2026", period="2")
  assert (data["period"]["start"], data["period"]["end"], data["rows"]) == ("2026-04-01", "2026-06-30", [])


async def test_the_kassaflodesanalys(books: Books) -> None:
  data = await answer(books, filing_reports.REPORTS_KASSAFLODESANALYS, period_id=str(books.period_id))
  assert (data["fiscal_period_id"], data["total_cash_flow"]) == (str(books.period_id), 800)


@pytest.mark.parametrize(("entity_type", "org_number", "shown"), [("enskild_firma", OWNER, "19800101-XXXX"), ("aktiebolag", "5566778899", "5566778899")])
async def test_the_reports_that_name_the_company_mask_only_a_sole_trader(books: Books, entity_type: str, org_number: str, shown: str) -> None:
  await books.settings(entity_type=entity_type, org_number=org_number)
  await books.session.execute(text("UPDATE companies SET org_number = :o WHERE id = :c"), {"o": org_number, "c": books.company_id})
  for operation in (filing_reports.REPORTS_BEHANDLINGSHISTORIK, filing_reports.REPORTS_BOKSLUTSBILAGOR):
    data = await answer(books, operation, period_id=str(books.period_id))
    assert data["company"]["org_number"] == shown
    assert data["period"]["fiscal_period_id"] == str(books.period_id)
    assert "id" not in data["period"]


async def test_the_events_of_the_behandlingshistorik_are_qualified(books: Books) -> None:
  entry = await books.verifikat("2026-05-02", ("1930", 10, 0), ("3001", 0, 10), committed_at="2026-05-02T10:00:00+00:00")
  data = await answer(books, filing_reports.REPORTS_BEHANDLINGSHISTORIK, period_id=str(books.period_id), category="verifikation")
  assert any(entry in event["event_id"] for event in data["events"])
  assert all("id" not in event for event in data["events"])
  outside = await run(books, filing_reports.REPORTS_BEHANDLINGSHISTORIK, period_id=str(books.period_id), from_date="2025-12-31")
  assert outside.code == "VALIDATION_ERROR"


async def test_the_signoffs_and_attachments_of_a_bilaga_are_qualified(books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
  report = {
    "company": {"name": "Testbolaget AB", "org_number": None},
    "period": {"id": str(books.period_id), "name": "2026", "start": "2026-01-01", "end": "2026-12-31"},
    "generated_at": "2027-01-01T00:00:00Z",
    "app_version": None,
    "checklist": {"items": [], "summary": {}},
    "accounts": [{"account": "1930", "signoff": {"id": "s", "note": None}, "attachments": [{"id": "a"}]}, {"signoff": None, "attachments": []}],
    "summary": {},
  }

  async def generated(*_: Any, **__: Any) -> dict[str, Any]:
    return report

  monkeypatch.setattr("api.reports.bokslutsbilagor.generate_bokslutsbilagor", generated)
  data = await answer(books, filing_reports.REPORTS_BOKSLUTSBILAGOR, period_id=str(books.period_id))
  assert data["accounts"] == [
    {"account": "1930", "signoff": {"signoff_id": "s", "note": None}, "attachments": [{"attachment_id": "a"}]},
    {"signoff": None, "attachments": []},
  ]


async def test_the_kpis_of_the_company_and_of_one_value(books: Books) -> None:
  whole = await answer(books, filing_reports.REPORTS_KPI, period_id=str(books.period_id))
  north = await answer(books, filing_reports.REPORTS_KPI, period_id=str(books.period_id), dim_no="1", dim_code="NORR")
  assert (whole["netResult"], north["netResult"]) == (800, 1000)


async def test_the_result_over_one_and_two_dimensions(books: Books) -> None:
  period = str(books.period_id)
  pnl = await answer(books, filing_reports.REPORTS_DIMENSION_PNL, period_id=period)
  assert (pnl["dimension"]["sie_dim_no"], pnl["net_total"]) == ("6", 800)
  march = await answer(books, filing_reports.REPORTS_DIMENSION_PNL, period_id=period, from_date="2026-03-01", to_date="2026-03-31")
  assert march["net_total"] == 1000
  cross = await answer(books, filing_reports.REPORTS_DIMENSION_CROSS, period_id=period, **AXES)
  assert (cross["accounts"], cross["total"]) == ({"from": "3000", "to": "8999"}, 800)
  cell = {"code_a": "NORR", "code_b": "WEB", "limit": "1"}
  lines = await answer(books, filing_reports.REPORTS_DIMENSION_CROSS_LINES, period_id=period, **AXES, **cell)
  assert [line["account_number"] for line in lines["lines"]] == ["3001"]
  untagged = await answer(books, filing_reports.REPORTS_DIMENSION_CROSS_LINES, period_id=period, **AXES, code_b="WEB")
  assert [line["account_number"] for line in untagged["lines"]] == ["5010"]


class TestTheAuditTrail:
  @pytest_asyncio.fixture(autouse=True)
  async def rows(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    # The v1 cursor codec is public_api's (a stub until it lands).
    monkeypatch.setattr("api.public_v1.service.decode_default_cursor", lambda cursor: json.loads(cursor) if cursor else None)
    monkeypatch.setattr("api.public_v1.service.encode_default_cursor", lambda row: json.dumps({"ts": row["created_at"], "id": row["id"]}))
    await books.session.execute(text("SET LOCAL session_replication_role = replica"))
    await books.session.execute(text("DELETE FROM audit_log WHERE company_id = :c"), {"c": books.company_id})
    before = {"org_number": OWNER, "bankgiro": "123-4567", "phone": "08-1", "swish": None, "tags": {"a": 1}}
    after = {"org_number": OWNER, "bankgiro": "765-4321", "phone": "08-1", "tags": {"a": True}}
    settings = {"action": "UPDATE", "table_name": "company_settings", "old_state": before, "new_state": after}
    await books.insert("audit_log", created_at="2026-03-03T09:14:00+00:00", **settings)
    await books.insert("audit_log", action="INSERT", table_name="customers", new_state={"name": "Acme"}, created_at="2026-03-02T09:14:00+00:00")

  @pytest.mark.parametrize("role", ["owner", "admin"])
  async def test_an_owner_or_admin_reads_the_snapshots(self, books: Books, role: str) -> None:
    await books.role(role)
    data = await answer(books, filing_reports.AUDIT_TRAIL_LIST)
    assert (data["snapshots_included"], data["next_cursor"]) == (True, None)
    assert data["entries"][0]["new_state"]["bankgiro"] == "765-4321"
    assert "changed_fields" not in data["entries"][0]

  async def test_a_member_reads_what_changed_and_never_the_snapshots(self, books: Books) -> None:
    await books.role("member")
    data = await answer(books, filing_reports.AUDIT_TRAIL_LIST)
    assert data["snapshots_included"] is False
    # A key only one side has changed even when it holds null, and true is not 1.
    assert [entry["changed_fields"] for entry in data["entries"]] == [["bankgiro", "swish", "tags"], ["name"]]
    assert all(entry["old_state"] is None and entry["new_state"] is None for entry in data["entries"])
    assert "1234" not in json.dumps([entry["changed_fields"] for entry in data["entries"]])
    assert OWNER not in json.dumps(data)

  async def test_the_filters_and_the_next_page(self, books: Books) -> None:
    only = await answer(books, filing_reports.AUDIT_TRAIL_LIST, action="INSERT", table_name="customers", from_date="2026-03-01", to_date="2026-03-03")
    assert [entry["table_name"] for entry in only["entries"]] == ["customers"]
    first = await answer(books, filing_reports.AUDIT_TRAIL_LIST, limit="1")
    assert [entry["table_name"] for entry in first["entries"]] == ["company_settings"]
    second = await answer(books, filing_reports.AUDIT_TRAIL_LIST, limit="1", cursor=first["next_cursor"])
    assert ([entry["table_name"] for entry in second["entries"]], second["next_cursor"]) == (["customers"], None)


async def test_the_reads_kept_from_mcp() -> None:
  """reports.kpi and reports.dimension-pnl have hand-written tools; the audit trail is more than an agent transcript should hold."""
  assert {op.id for op in FILING_REPORT_OPERATIONS if op.mcp is None} == {"reports.kpi", "reports.dimension-pnl", "audit-trail.list"}
  assert {"gnubok_get_kpi_report", "gnubok_get_dimension_pnl"} <= set(TOOL_SCOPE_MAP)
