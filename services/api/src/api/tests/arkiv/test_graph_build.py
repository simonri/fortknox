"""Port of src/lib/arkiv/graph/__tests__/build.test.ts and build-matched-transactions.test.ts, against the real tables. The order of
every node and link, and the rarer branches, are pinned by tests/parity/arkiv/test_parity_arkiv_api02_part1.py."""

from datetime import date, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.arkiv.graph.build import GRAPH_VERSION, build_company_graph, months_back_iso
from api.arkiv.graph.snapshot import get_company_graph, mark_company_graph_stale
from api.arkiv.graph.types import CompanyGraph
from api.tests.arkiv.books import Books
from api.tests.arkiv.conftest import break_table, insert_agreement, insert_fact, insert_obligation, insert_party
from api.tests.banking.match_fakes import insert_invoice
from api.tests.documents.conftest import row
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, insert_fiscal_period, post
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TODAY = "2026-10-01"


@pytest.fixture
def books(session: AsyncSession, tenant: Seeded) -> Books:
  return Books(session, tenant)


async def draw(books: Books) -> CompanyGraph:
  return await build_company_graph(books.session, books.tenant.company_id, TODAY)


def node(graph: CompanyGraph, ref: str) -> dict[str, Any]:
  return dict(next(n for n in graph["nodes"] if n["ref"] == ref))


def refs(graph: CompanyGraph) -> set[str]:
  return {n["ref"] for n in graph["nodes"]}


def evidence(graph: CompanyGraph, source: str, target: str, kind: str) -> dict[str, Any] | None:
  return next((link["evidence"] for link in graph["links"] if (link["source"], link["target"], link["kind"]) == (source, target, kind)), None)


class TestBuildCompanyGraph:
  async def test_draws_accounts_with_movement_counterparties_from_what_invoices_booked_and_folds_the_rest(self, books: Books) -> None:
    session, tenant = books.session, books.tenant
    await books.account("3010", "Konsultintäkter")
    await books.account("1930", "Företagskonto")
    party = await insert_party(session, tenant, "Startplattan AB")
    quiet = await insert_party(session, tenant, "Quiet AB")
    customer = await books.owned("customers", name="Startplattan AB", party_id=party)
    invoice = await insert_invoice(session, tenant.company_id, tenant.user_id, customer_id=customer)
    await books.entry("2026-09-15", {"3010": -60000, "1930": 60000}, "invoice_created", invoice)
    rent = await books.entry("2026-08-25", {"5010": 12500, "1930": -12500})
    # A storno cancels its original only when both are summed: reversed entries stay in, as in the reports.
    reversed_entry = await books.entry("2026-07-01", {"6110": 100, "1930": -100})
    await books.entry("2026-07-01", {"6110": -100, "1930": 100}, "storno", reverses_id=reversed_entry)
    await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": reversed_entry})
    await books.document("kvitto.pdf", "receipt", rent)
    await books.document("kvitto2.pdf", "receipt")

    graph = await draw(books)
    assert {
      "account:3010",
      "account:1930",
      "account:5010",
      f"party:{party}",
      "parties:others",
      "documents:receipts_invoices",
      "authority:skatteverket",
      "authority:bolagsverket",
    } <= refs(graph)
    assert f"party:{quiet}" not in refs(graph)
    assert node(graph, "account:3010")["label"] == "3010 Konsultintäkter"
    receipts = node(graph, "documents:receipts_invoices")
    assert (receipts["label"], receipts["meta"]["count"]) == ("Kvitton och fakturor, 2 st", 2)
    assert set(receipts["meta"]["sample"]) == {"kvitto.pdf", "kvitto2.pdf"}
    paid = evidence(graph, f"party:{party}", "account:3010", "posting")
    assert paid and (paid["amount"], paid["entries"]) == (60000, 1)
    assert evidence(graph, "documents:receipts_invoices", "account:5010", "posting") == {"kind": "aggregate", "amount": 12500, "documents": 1}
    assert graph["series"]["account:3010"][graph["months"].index("2026-09")] == 60000
    assert node(graph, "account:6110")["meta"]["movement"] == 200
    assert next(c["count"] for c in graph["clusters"] if c["id"] == "ledger") == 4
    assert graph["company"] == {"ref": f"company:{tenant.company_id}", "name": "Exempelbolaget AB"}
    assert (graph["version"], graph["period"], graph["truncated"]) == (GRAPH_VERSION, {"from": "2025-10-01", "to": TODAY}, False)

  async def test_reads_the_ledger_past_1000_rows(self, books: Books) -> None:
    entry = await insert_draft_journal_entry(books.session, books.tenant, voucher_number=9001, entry_date=date(2026, 9, 15))
    await books.session.execute(
      text("""
        INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, sort_order)
        SELECT :je, CASE WHEN n = 0 THEN '3010' ELSE '1930' END, CASE WHEN n = 0 THEN 0 ELSE 1 END, CASE WHEN n = 0 THEN 1200 ELSE 0 END, n
        FROM generate_series(0, 1200) AS n
      """),
      {"je": entry},
    )
    await post(books.session, entry)
    graph = await draw(books)
    assert (node(graph, "account:1930")["meta"]["movement"], node(graph, "account:3010")["meta"]["movement"]) == (1200, 1200)
    assert graph["truncated"] is False

  async def test_ties_an_agreement_to_its_counterparty_its_source_the_accounts_that_paid_it_and_what_it_produces_next(self, books: Books) -> None:
    session, tenant = books.session, books.tenant
    entry = await books.entry("2026-09-30", {"2350": 10417, "8410": 4625, "1930": -15042})
    almi = await insert_party(session, tenant, "Almi Stockholm AB")
    contract = await books.document("Skuldebrev.pdf", "agreement.loan")
    certificate = await books.document("Registreringsbevis.pdf", "registration.bolagsverket")
    agreement = await insert_agreement(
      session, tenant, contract, kind="loan", title="Låneavtal Almi", ends_on="2031-01-31", principal=500000, counterparty_party_id=almi
    )
    paid = await insert_obligation(session, tenant, agreement, "2026-09-30", "matched", kind="amortisation", amount=10417, direction="out")
    await session.execute(
      text("UPDATE transactions SET journal_entry_id = :je WHERE id = (SELECT transaction_id FROM agreement_obligations WHERE id = :o)"),
      {"je": entry, "o": paid},
    )
    due = await insert_obligation(session, tenant, agreement, "2026-10-31", "expected", kind="amortisation", amount=10417, direction="out")
    org_number = await insert_fact(session, tenant, "org_number", "5560167452", valid_from="2026-03-04", source_document_id=certificate)
    person = await books.employee("Markus", "H")
    deadline = await books.deadline("Momsdeklaration", "2026-11-12")
    missing = await books.add(
      "arkiv_findings",
      kind="document_expected",
      key="rent",
      severity="info",
      subject_kind="company",
      detail={"rule": "rent", "expected_type": "agreement.rental", "evidence": {"accounts": ["8410"]}},
    )

    graph = await draw(books)
    ref = f"agreement:{agreement}"
    assert node(graph, ref)["meta"] == {
      "agreement_kind": "loan",
      "status": "active",
      "ends_on": "2031-01-31",
      "amount": None,
      "period": None,
      "principal": 500000,
    }
    assert evidence(graph, ref, f"party:{almi}", "party")
    assert evidence(graph, ref, f"document:{contract}", "source")
    assert evidence(graph, ref, "account:2350", "matched") == {"kind": "match", "amount": 10417, "payments": 1}
    assert evidence(graph, ref, "account:8410", "matched")
    assert evidence(graph, ref, f"obligation:{due}", "upcoming")
    assert node(graph, f"obligation:{due}")["label"] == "amortisation 2026-10-31, 10 417 kr"
    assert f"obligation:{paid}" not in refs(graph)
    assert evidence(graph, f"fact:{org_number}", f"document:{certificate}", "source")
    assert evidence(graph, "authority:bolagsverket", f"fact:{org_number}", "authority")
    assert evidence(graph, "authority:skatteverket", f"deadline:{deadline}", "authority")
    expected = node(graph, f"expected:{missing}")
    assert (expected["label"], expected["meta"]["missing"], expected["meta"]["rule"]) == ("Saknas: agreement.rental", True, "rent")
    assert evidence(graph, f"expected:{missing}", "account:8410", "expected")
    assert node(graph, f"person:{person}")["label"] == "Markus H"
    assert {n["ref"] for n in graph["nodes"] if n["cluster"] == "document"} == {f"document:{contract}", f"document:{certificate}"}
    assert node(graph, f"document:{contract}")["meta"]["created_at"].endswith("+00:00")

  async def test_surfaces_a_read_error_instead_of_drawing_half_a_company(self, books: Books) -> None:
    await break_table(books.session, "chart_of_accounts")
    with pytest.raises(Exception, match='graph read failed: relation "chart_of_accounts" does not exist'):
      await draw(books)

  async def test_finds_a_counterparty_on_the_bank_side_through_its_alias_dates_its_last_payment_and_fades_one_not_paid_for_months(self, books: Books) -> None:
    interest = await books.entry("2026-08-31", {"8410": 2331, "1930": -2331})
    outlay = await books.entry("2026-06-12", {"6540": 545, "1930": -545})
    almi = await insert_party(books.session, books.tenant, "Almi Företagspartner")
    higgsfield = await insert_party(books.session, books.tenant, "Higgsfield")
    await books.alias("ALMI FÖRETAG", almi)
    await books.alias("Higgsfield Utlägg", higgsfield)
    await books.bank_row("2026-08-31", interest, "ALMI FÖRETAG")
    await books.bank_row("2026-06-12", outlay, "Higgsfield Utlägg")
    graph = await draw(books)
    assert node(graph, f"party:{almi}")["meta"] == {
      "party_kind": "company",
      "flow": 4662,
      "last_seen": "2026-08-31",
      "active": True,
      "documented": False,
    }
    assert node(graph, f"party:{higgsfield}")["meta"].items() >= {"last_seen": "2026-06-12", "active": False}.items()
    paid = evidence(graph, f"party:{almi}", "account:8410", "posting")
    assert paid and paid["amount"] == 2331

  async def test_ties_a_person_to_the_accounts_their_salary_runs_booked_and_a_registration_to_the_accounts_it_moves_and_its_deadlines(
    self, books: Books
  ) -> None:
    person = await books.employee("Markus", "Henriksson")
    run = await books.owned("salary_runs", period_year=2026, period_month=9, payment_date=date(2026, 9, 25))
    await books.add(
      "salary_run_employees",
      salary_run_id=run,
      employee_id=person,
      employment_degree=Decimal(100),
      monthly_salary=Decimal(30000),
      salary_type="monthly",
      gross_salary=Decimal(30000),
    )
    await books.entry("2026-09-25", {"7210": 30000, "2710": -9000, "1930": -21000}, "salary_payment", run)
    await books.entry("2026-09-10", {"2610": -2500, "1930": 2500})
    vat = await insert_fact(books.session, books.tenant, "vat_registered", "yes", valid_from="2025-11-07")
    deadline = await books.deadline("Momsdeklaration", "2026-10-12", tax_deadline_type="moms_quarterly")
    graph = await draw(books)
    paid = evidence(graph, f"person:{person}", "account:7210", "role")
    assert paid and (paid["amount"], paid["payments"]) == (30000, 1)
    moved = evidence(graph, f"fact:{vat}", "account:2610", "link")
    assert moved and moved["kind"] == "rule"
    due = evidence(graph, f"fact:{vat}", f"deadline:{deadline}", "upcoming")
    assert due and due["kind"] == "rule"
    assert evidence(graph, "authority:skatteverket", f"fact:{vat}", "authority")
    # The payroll tie is by the accounts the runs booked, not a hard-coded 7010.
    assert evidence(graph, f"person:{person}", "account:7010", "role") is None

  async def test_draws_a_bank_side_counterpart_with_no_party_as_a_merchant_node_folded_across_the_bank_spellings(self, books: Books) -> None:
    august = await books.entry("2026-08-31", {"8410": 2331, "1930": -2331})
    july = await books.entry("2026-07-31", {"8410": 2331, "1930": -2331})
    card = await books.entry("2026-09-03", {"6540": 1985, "1930": -1985})
    anthropic = await insert_party(books.session, books.tenant, "Anthropic, PBC")
    await books.bank_row("2026-08-31", august, "ALMI FÖRETAG Autogiro")
    await books.bank_row("2026-07-31", july, "ALMI FÖRETAG")
    await books.bank_row("2026-09-03", card, "ANTHROPIC* CLAUDE SUB SAN FRANCISCO")
    graph = await draw(books)
    almi = node(graph, "merchant:almi-företag")
    assert (almi["kind"], almi["cluster"], almi["label"]) == ("merchant", "party", "Almi Företag")
    assert almi["meta"].items() >= {"last_seen": "2026-08-31", "active": True, "payments": 2}.items()
    paid = evidence(graph, "merchant:almi-företag", "account:8410", "posting")
    assert paid and (paid["amount"], paid["entries"]) == (4662, 2)
    # The card text "ANTHROPIC* ..." and the party "Anthropic, PBC" clean to the same key: one counterpart, the party.
    assert node(graph, f"party:{anthropic}")["meta"].items() >= {"last_seen": "2026-09-03", "active": True}.items()
    assert not any(ref.startswith("merchant:anthropic") for ref in refs(graph))

  async def test_draws_no_merchant_for_a_salary_transfer_or_an_own_withdrawal_and_ties_a_ledger_fact_to_what_it_was_read_from(self, books: Books) -> None:
    session, tenant = books.session, books.tenant
    almi = await insert_party(session, tenant, "Almi Företagspartner")
    await books.alias("ALMI FÖRETAG", almi)
    for day, lines, bank_text in (
      ("2026-09-25", {"7210": 70000, "1930": -70000}, "LÖN Juli Emil Överföring VIA Internet"),
      ("2026-09-01", {"2320": -400000, "1930": 400000}, "Utbetalning"),
      ("2026-09-03", {"5420": 1985, "1930": -1985}, "FIGMA"),
      ("2026-08-31", {"8410": 2331, "1930": -2331}, "ALMI FÖRETAG"),
    ):
      await books.bank_row(day, await books.entry(day, lines), bank_text, lines["1930"])
    salary = await insert_fact(session, tenant, "monthly_salary_cost", "70 000 kr/mån", sources=[{"accounts": "7000-7399", "months": 1}])
    baseline = await insert_fact(session, tenant, "monthly_cost_baseline", "5420: typiskt 1 985 kr/mån", sources=[{"account": "5420", "months": 3}])
    loan = await insert_fact(session, tenant, "loan_balance", "400 000 kr (2320)", sources=[{"accounts": [{"account": "2320", "balance": 400000}]}])
    top = await insert_fact(session, tenant, "top_counterparty", "Almi: 2 331 kr (12 mån)", sources=[{"node": f"party:{almi}"}])
    graph = await draw(books)
    assert [n["label"] for n in graph["nodes"] if n["kind"] == "merchant"] == ["Figma"]
    read = evidence(graph, f"fact:{salary}", "account:7210", "link")
    assert read and (read["kind"], read["movement"]) == ("derived", 70000)
    typical = evidence(graph, f"fact:{baseline}", "account:5420", "link")
    assert typical and typical["kind"] == "derived"
    assert evidence(graph, f"fact:{loan}", "account:2320", "link")
    assert evidence(graph, f"fact:{top}", f"party:{almi}", "link")
    # No authority claims a ledger fact.
    assert not any(link["target"] == f"fact:{salary}" and link["kind"] == "authority" for link in graph["links"])

  async def test_reads_open_deadlines_only_the_stored_status_outlives_a_tick_off_and_a_dismissal(self, books: Books) -> None:
    open_one = await books.deadline("Momsdeklaration", "2026-10-12")
    await books.deadline("Klar", "2026-10-12", is_completed=True)
    await books.deadline("Avfärdad", "2026-10-12", dismissed_at="2026-09-01T00:00:00Z")
    await books.deadline("Långt bort", "2027-01-12")
    graph = await draw(books)
    assert [n["ref"] for n in graph["nodes"] if n["kind"] == "deadline"] == [f"deadline:{open_one}"]

  async def test_another_companys_rows_are_not_drawn(self, books: Books) -> None:
    await books.entry("2026-09-15", {"3010": -60000, "1930": 60000})
    graph = await build_company_graph(books.session, uuid4(), TODAY)
    assert refs(graph) == {"authority:skatteverket", "authority:bolagsverket"}


class TestManyMatchedPayments:
  AGREEMENTS, MONTHS = 25, 10

  async def _pay(self, books: Books) -> list[UUID]:
    """25 loans, each paid monthly for ten months: one matched obligation, bank row and verifikat per payment."""
    await insert_fiscal_period(
      books.session, books.tenant.user_id, books.tenant.company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025"
    )
    agreements = []
    for n in range(self.AGREEMENTS):
      document = await books.document(f"Lån {n}.pdf", "agreement.loan")
      agreement = await insert_agreement(books.session, books.tenant, document, kind="loan", title=f"Lån {n}", principal=500000)
      agreements.append(agreement)
      for month in range(self.MONTHS):
        day = (date(2025, 12, 28) + timedelta(days=28 * month)).isoformat()
        entry = await books.entry(day, {"2350": 1000, "1930": -1000})
        await books.add(
          "agreement_obligations",
          agreement_id=agreement,
          kind="amortisation",
          due_on=day,
          amount=1000,
          status="matched",
          transaction_id=await books.bank_row(day, entry, "Banken"),
        )
    return agreements

  async def test_ties_every_agreement_to_the_accounts_that_paid_it(self, books: Books) -> None:
    agreements = await self._pay(books)
    graph = await draw(books)
    matched = {(link["source"], link["target"]): link["evidence"] for link in graph["links"] if link["kind"] == "matched"}
    paid = {"kind": "match", "amount": 1000 * self.MONTHS, "payments": self.MONTHS}
    assert matched == {(f"agreement:{a}", f"account:{account}"): paid for a in agreements for account in ("2350", "1930")}

  async def test_fails_the_graph_when_the_matched_transactions_cannot_be_read(self, books: Books) -> None:
    await break_table(books.session, "transactions")
    with pytest.raises(Exception, match='graph read failed: relation "transactions" does not exist'):
      await draw(books)


class TestStoredGraph:
  """What the company facts read (snapshot.ts getCompanyGraph), over a real graph; snapshot.test.ts itself is in test_graph_snapshot.py."""

  async def test_serves_the_stored_graph_until_it_is_stale_old_or_of_an_older_builder(self, books: Books) -> None:
    session, company_id = books.session, books.tenant.company_id
    first = await get_company_graph(session, company_id, today=TODAY)
    await books.entry("2026-09-15", {"3010": -60000, "1930": 60000})
    assert await get_company_graph(session, company_id, today=TODAY) == first
    stored = await row(session, "SELECT node_count, link_count, stale FROM arkiv_graph_snapshots WHERE company_id = :c", c=company_id)
    assert stored == {"node_count": len(first["nodes"]), "link_count": len(first["links"]), "stale": False}

    await mark_company_graph_stale(session, company_id)
    second = await get_company_graph(session, company_id, today=TODAY)
    assert "account:3010" in refs(second)

    for change in ("computed_at = now() - interval '25 hours'", "graph = jsonb_set(graph, '{version}', '2')"):
      await session.execute(text(f"UPDATE arkiv_graph_snapshots SET {change} WHERE company_id = :c"), {"c": company_id})
      rebuilt = await get_company_graph(session, company_id, today=TODAY)
      assert rebuilt["computed_at"] > second["computed_at"]
      second = rebuilt


class TestMonthsBack:
  async def test_a_day_the_month_lacks_rolls_into_the_next(self) -> None:
    assert [months_back_iso("2026-10-01", n) for n in (0, 9, 10, 12)] == ["2026-10-01", "2026-01-01", "2025-12-01", "2025-10-01"]
    assert (months_back_iso("2026-03-31", 1), months_back_iso("2028-02-29", 12)) == ("2026-03-03", "2027-03-01")
