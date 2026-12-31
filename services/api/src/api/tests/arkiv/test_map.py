"""Port of src/lib/arkiv/__tests__/map.test.ts over a real archive."""

import json
from typing import Any

import pytest
from api.arkiv.map import build_arkiv_map
from api.tests.arkiv.conftest import break_table, insert, insert_agreement, insert_extraction, insert_fact, insert_obligation
from api.tests.documents.conftest import insert_doc
from api.tests.fixtures.pg import Seeded
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def settled(value: str) -> dict[str, str]:
  return {"value": value, "normalized": value}


async def name_company(session: AsyncSession, tenant: Seeded, org_number: str | None) -> None:
  await session.execute(text("UPDATE companies SET name = 'Arcim Technology AB', org_number = :o WHERE id = :c"), {"o": org_number, "c": tenant.company_id})


async def document(session: AsyncSession, tenant: Seeded, file_name: str, doc_type: str | None, day: str, **columns: Any) -> Any:
  row = {"admission_state": "admitted", **columns}
  return await insert_doc(session, tenant, file_name=file_name, doc_type=doc_type, created_at=f"{day}T10:00:00Z", **row)


class TestBuildArkivMap:
  async def test_draws_the_company_its_documents_running_agreements_registered_facts_and_what_waits(self, session: AsyncSession, tenant: Seeded) -> None:
    await name_company(session, tenant, "559538-6219")
    invoice = await document(session, tenant, "IMG_1.jpg", "supplier_invoice", "2026-09-15")
    await document(session, tenant, "reg.pdf", "registration.bolagsverket", "2026-09-14")
    contract = await document(session, tenant, "lån.pdf", "agreement.loan", "2026-09-13")
    await document(session, tenant, "x.pdf", None, "2026-09-12")
    # Bank responses and XML payloads are archives, never documents; a held document is not admitted.
    await document(session, tenant, "svar.json", None, "2026-09-16", mime_type="application/json")
    await document(session, tenant, "held.pdf", "receipt", "2026-09-16", admission_state="held")
    payload = {"supplier_name": settled("Rollup-Kungen"), "invoice_number": settled("215066768"), "invoice_date": settled("2026-04-10")}
    await insert_extraction(session, tenant, invoice, "supplier_invoice", payload)
    await insert_extraction(session, tenant, contract, "agreement.loan", {}, review_fields=["principal"])
    loan = await insert_agreement(
      session, tenant, contract, title="Lån 500050956", kind="loan", counterparty_name="Almi", amount=10417, period="monthly", ends_on="2031-02-02"
    )
    await insert_agreement(session, tenant, None, title="Gammalt", status="ended", origin="manual")
    for due_on, status in (("2026-11-01", "expected"), ("2026-10-01", "expected"), ("2026-09-01", "missed")):
      await insert_obligation(session, tenant, loan, due_on, status)
    await insert_fact(session, tenant, "vat_period", "Helt beskattningsår")
    await insert_fact(session, tenant, "board", "b" * 300, valid_from="2026-05-22")
    await insert_fact(session, tenant, "minutes_decisions", "x", single_valued=False)
    for status in ("open", "open", "dismissed"):
      key = f"document_stuck:{len(status)}{await document(session, tenant, 'n.pdf', 'other', '2026-09-01')}"
      await insert(
        session, "arkiv_findings", company_id=tenant.company_id, kind="document_stuck", key=key, severity="info", subject_kind="company", status=status
      )

    drawn = await build_arkiv_map(session, tenant.company_id)

    assert drawn["company"] == {"name": "Arcim Technology AB", "org_number": "559538-6219", "record_ref": f"company:{tenant.company_id}"}
    documents = drawn["documents"]
    assert documents["total"] == 7
    assert documents["by_group"] == {"agreements": 1, "authority": 1, "corporate": 0, "receipts_invoices": 1, "statements": 0, "other": 4}
    assert documents["latest"][0] == {
      "record_ref": f"document:{invoice}",
      "title": "Faktura Rollup-Kungen 215066768",
      "file_name": "IMG_1.jpg",
      "type": "supplier_invoice",
      "date": "2026-04-10",
    }
    assert documents["latest"][3]["date"] == "2026-09-12"
    assert drawn["agreements"] == [
      {
        "record_ref": f"agreement:{loan}",
        "title": "Lån 500050956",
        "kind": "loan",
        "counterparty": "Almi",
        "amount": 10417,
        "period": "monthly",
        "ends_on": "2031-02-02",
        "next_payment": "2026-10-01",
      }
    ]
    assert [(f["predicate"], f["valid_from"]) for f in drawn["company_facts"]] == [("board", "2026-05-22"), ("vat_period", None)]
    assert drawn["company_facts"][0]["value"] == "b" * 199 + "…"
    assert drawn["waiting"] == {"questions": 1, "findings": 2}
    assert "gnubok_ask_document" in " ".join(drawn["how_to"])
    assert len(json.dumps(drawn, ensure_ascii=False)) < 8000

  async def test_lists_the_ledger_facts_after_the_registrations_every_value_of_a_many_valued_fact_by_size_capped(
    self, session: AsyncSession, tenant: Seeded
  ) -> None:
    await name_company(session, tenant, None)
    for i in range(14):
      value = {"account": f"50{i:02d}", "median": (i + 1) * 100}
      await insert_fact(session, tenant, "monthly_cost_baseline", f"50{i:02d}: typiskt {(i + 1) * 100} kr/mån", value=value, single_valued=False)
    for name, flow, shown in (("Konsult", 197130, "197 130"), ("Almi", 500000, "500 000")):
      await insert_fact(session, tenant, "top_counterparty", f"{name}: {shown} kr (12 mån)", value={"name": name, "flow": flow}, single_valued=False)
    await insert_fact(session, tenant, "employee_count", "2 aktiva anställda i lönesystemet", value=2)
    await insert_fact(session, tenant, "org_number", "5595386219")

    drawn = await build_arkiv_map(session, tenant.company_id)
    # The registration certificate settles the number the company row never got.
    assert drawn["company"]["org_number"] == "5595386219"
    facts = drawn["company_facts"]
    assert [f["predicate"] for f in facts[:2]] == ["org_number", "employee_count"]
    assert facts[1]["label"] == "Anställda i lönesystemet"
    assert [f["value"] for f in facts if f["predicate"] == "top_counterparty"] == ["Almi: 500 000 kr (12 mån)", "Konsult: 197 130 kr (12 mån)"]
    baselines = [f["value"] for f in facts if f["predicate"] == "monthly_cost_baseline"]
    assert (len(baselines), baselines[0], baselines[-1]) == (12, "5013: typiskt 1400 kr/mån", "5002: typiskt 300 kr/mån")

  async def test_outside_the_brain_draws_the_raw_map(self, session: AsyncSession, tenant: Seeded) -> None:
    await name_company(session, tenant, None)
    contract = await document(session, tenant, "Convertible Loan Agreement.pdf", "agreement.loan", "2026-09-15")
    await insert_extraction(session, tenant, contract, "agreement.loan", {"signed_on": settled("2026-01-01")}, review_fields=["principal"])
    await insert_agreement(session, tenant, contract)
    await insert_fact(session, tenant, "org_number", "5595386219")
    # Nothing a model read out of the document is fetched.
    for table in ("agreement_obligations", "company_facts", "document_extractions", "arkiv_findings"):
      await break_table(session, table)
    drawn = await build_arkiv_map(session, tenant.company_id, brain=False)
    assert drawn["company"]["org_number"] is None
    assert drawn["documents"]["latest"] == [
      {
        "record_ref": f"document:{contract}",
        "title": "Låneavtal",
        "file_name": "Convertible Loan Agreement.pdf",
        "type": "agreement.loan",
        "date": "2026-09-15",
      }
    ]
    assert (drawn["agreements"], drawn["company_facts"], drawn["waiting"]) == ([], [], {"questions": 0, "findings": 0})
    how = " ".join(drawn["how_to"])
    assert all(tool in how for tool in ("gnubok_list_records", "gnubok_read_document", "ask_document"))
    assert not any(tool in how for tool in ("propose_fact", "fact_history", "record_links"))

  async def test_raises_with_the_failing_read(self, session: AsyncSession, tenant: Seeded) -> None:
    await break_table(session, "company_facts")
    with pytest.raises(Exception, match='map read failed: relation "company_facts" does not exist'):
      await build_arkiv_map(session, tenant.company_id)
