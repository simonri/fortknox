"""What Accounted's owner tax tests left out of corporate.api.04: the page's view of the register, the special list, the ÅRL 5:18 note on
real loans, how a counterparty is found by name, the fields a patch keeps, the KU20 file and the documents' pages."""

import re
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pypdfium2
import pytest
from api.corporate import people
from api.corporate.capital import ku31
from api.corporate.http import data_response
from api.corporate.owner_tax import insiders, ku20, loans, loans_view, pdf, repository
from api.corporate.owner_tax.k10 import load_k10_year
from api.models.platform import Ku20SpecificationNumber
from api.tests.bookkeeping.conftest import answers
from api.tests.corporate.test_owner_tax_services import NO_FIGURES, World, lent
from api.tests.corporate.test_owner_tax_services import insiders_of as insiders_of
from api.tests.corporate.test_owner_tax_services import world as world
from api.tests.corporate.test_owner_tax_services import year as year

pytestmark = pytest.mark.asyncio

ANNAS_NUMBER = "19800101-1231"


async def test_the_view_names_the_parties_and_holds_the_register_against_the_ledger(world: World, insiders_of: Any) -> None:
  insiders_of(holders={world.anna: Decimal(60)})
  borrowed = await world.loan(world.anna)
  await world.interest(borrowed, "8000.5", 2_400)
  prohibited = await world.loan(
    world.bo, direction="lends", account="1685", relation="related_person", related_to_party_id=UUID(world.anna), start_date=date(2026, 5, 1)
  )
  view = await loans_view.load_owner_loans_view(world.ctx, "2026-10-29")
  assert data_response(view).status_code == 200
  first, second = view["loans"]
  assert (first["owner_loan_id"], second["owner_loan_id"]) == (prohibited, borrowed)
  assert first["party"] == {"party_id": world.bo, "name": "Bo Ek", "kind": "person", "identity": None}
  assert first["related_to"] == {"party_id": world.anna, "name": "Anna Ek"}
  assert first["loan_ban"]["status"] == "prohibited"
  assert second["party"]["identity"] == "XXXXXXXX-1234"
  assert second["related_to"] is None
  assert second["interest"] == [{"income_year": 2026, "interest_amount": Decimal("8000.5"), "tax_withheld": 2_400}]
  assert not {"id", "party_id", "related_to_party_id", "created_at"} & set(first)
  assert (view["as_of"], view["flagged"]) == ("2026-10-29", 1)
  # Nothing is booked.
  differences = [(r["account"], r["register_amount"], r["ledger_amount"], r["difference"]) for r in view["reconciliation"]]
  assert differences == [("1685", 200_000, 0, -200_000), ("2893", 200_000, 0, -200_000)]


async def test_the_special_list_of_a_year(world: World, insiders_of: Any) -> None:
  insiders_of(holders={world.anna: Decimal(60), world.holding: Decimal(40)}, board=[world.anna])
  business = {"direction": "lends", "account": "1685", "exception": "business_loan"}
  await world.loan(world.holding, **business)
  await world.loan(world.anna, **business)
  await world.loan(world.bo, **business, relation="related_person", related_to_party_id=UUID(world.anna), start_date=date(2025, 1, 1))
  await world.loan(world.anna, **business, start_date=date(2024, 1, 1), status="repaid", repaid_on=date(2025, 1, 1), outstanding=0)
  await world.loan(world.anna, direction="lends", account="1685")
  view = await loans_view.load_owner_loans_view(world.ctx, "2026-10-29")
  rows = await loans_view.special_list(world.ctx, view, 2026)
  assert [(r["party_name"], r["relation_sv"]) for r in rows] == [
    ("Bo Ek", "Närstående (make, sambo eller släkting)"),
    ("Anna Ek", "Aktieägare, Styrelseledamot"),
    ("Holding AB", "Aktieägare"),
  ]
  assert rows[0]["exception_sv"] == "Affärsmässigt lån till låntagarens rörelse (21 kap. 2 § första stycket 2 ABL)"
  assert [r["repaid_on"] for r in await loans_view.special_list(world.ctx, view, 2025)] == ["2025-01-01", None]
  turned = {**view, "loans": view["loans"][::-1]}
  assert await loans_view.special_list(world.ctx, turned, 2026) == rows


async def test_the_circle_is_read_on_the_start_date_and_today_only_the_start_date_of_a_loan_to_come(
  world: World, insiders_of: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
  def on(day: str) -> insiders.InsiderSnapshot:
    return insiders.InsiderSnapshot(holders={}, board=frozenset({world.bo} if day == "2026-10-29" else ()), ceo=frozenset())

  answers(monkeypatch, insiders, "load_insider_timeline", on)

  async def ban(start_date: str) -> str:
    preview = (await loans.create_owner_loan(world.ctx, lent(world, party={"party_id": world.bo}, start_date=start_date), dry_run=True)).preview
    return str(preview["loan_ban"]["status"])

  assert [await ban(day) for day in ("2026-03-01", "2026-12-01")] == ["prohibited", "outside_circle"]


async def test_the_note_counts_what_is_owed_by_the_board_and_the_vd_on_the_balance_day(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
  snapshot = insiders.InsiderSnapshot(holders={world.holding: Decimal(40)}, board=frozenset({world.anna, world.bo}), ceo=frozenset({world.anna}))
  answers(monkeypatch, insiders, "load_insider_timeline", lambda _day: snapshot)
  lends = {"direction": "lends", "account": "1685"}
  await world.loan(world.anna, **lends, outstanding=50_000)
  await world.loan(world.bo, direction="lends", kind="security", account=None, outstanding=0)
  await world.loan(world.holding, **lends)
  await world.loan(world.bo, **lends, status="repaid", outstanding=0, repaid_on=date(2026, 12, 31))
  await world.loan(world.anna)
  note = await loans_view.load_board_loans_note(world.ctx, "2026-12-31")
  assert [(c["category"], c["loans_total"], c["securities_total"]) for c in note["categories"]] == [("board", 0, 200_000), ("ceo", 50_000, 0)]
  assert (await loans_view.load_board_loans_note(world.ctx, "2026-02-28"))["applicable"] is False


class TestTheCounterparty:
  async def test_a_name_finds_the_one_person_who_has_it(self, world: World, insiders_of: Any) -> None:
    insiders_of(board=[world.bo])
    preview = (await loans.create_owner_loan(world.ctx, lent(world, party={"name": " bo ek "}), dry_run=True)).preview
    assert preview["party"] == {"party_id": world.bo, "name": "bo ek", "kind": "person"}
    assert preview["loan_ban"]["status"] == "prohibited"

  async def test_a_company_is_found_by_its_org_number(self, world: World, insiders_of: Any) -> None:
    await world.run("UPDATE parties SET org_number = '5560160680' WHERE company_id = :c AND id = :i", i=UUID(world.holding))
    named = lent(world, party={"name": "Holding", "org_number": "556016-0680"})
    preview = (await loans.create_owner_loan(world.ctx, named, dry_run=True)).preview
    assert preview["party"] == {"party_id": world.holding, "name": "Holding", "kind": "company"}

  async def test_someone_new_is_registered_and_asked_about(self, world: World, insiders_of: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    ensured = answers(monkeypatch, people, "ensure_register_party", world.bo)
    for name in ("Cecilia", "%", "B_ Ek"):
      outcome = await loans.create_owner_loan(world.ctx, lent(world, party={"name": name}), dry_run=False)
      assert (outcome.data["party_id"], [w["code"] for w in outcome.warnings]) == (world.bo, ["OWNER_LOAN_PARTY_UNKNOWN"])
    assert len(ensured) == 3

  async def test_a_party_of_another_company_is_refused(self, world: World, insiders_of: Any) -> None:
    stranger = lent(world, party={"party_id": NO_FIGURES})
    assert (await loans.create_owner_loan(world.ctx, stranger, dry_run=False)).code == "BOLAGET_PARTY_NOT_FOUND"


async def test_a_patch_keeps_what_it_does_not_name_and_clears_what_it_empties(world: World, insiders_of: Any) -> None:
  loan_id = await world.loan(
    world.bo, direction="lends", account="1685", relation="related_person", related_to_party_id=UUID(world.anna), terms="Vid anfordran", note="n"
  )
  patch = {"owner_loan_id": loan_id, "outstanding": Decimal("100.005"), "terms": " ", "interest_rate": None}
  preview = (await loans.update_owner_loan(world.ctx, patch, dry_run=True)).preview
  assert (preview["before"]["outstanding"], preview["after"]["outstanding"]) == (200_000, Decimal("100.01"))
  outcome = await loans.update_owner_loan(world.ctx, patch, dry_run=False)
  assert [w["code"] for w in outcome.warnings] == ["LOAN_BAN_PROHIBITED"]
  row = await repository.owner_loan(world.session, world.ctx.company_id, loan_id)
  assert row is not None
  assert (row["outstanding"], row["terms"], row["interest_rate"], row["note"]) == (Decimal("100.01"), None, None, "n")
  assert (row["relation"], row["related_to_party_id"], row["account"], row["principal"]) == ("related_person", world.anna, "1685", 200_000)
  # A relation that goes through nobody drops the insider.
  await loans.update_owner_loan(world.ctx, {"owner_loan_id": loan_id, "relation": "group_insider"}, dry_run=False)
  row = await repository.owner_loan(world.session, world.ctx.company_id, loan_id)
  assert row is not None
  assert (row["relation"], row["related_to_party_id"]) == ("group_insider", None)


async def test_repaid_needs_its_day_not_before_the_loan(world: World, insiders_of: Any) -> None:
  loan_id = await world.loan(world.anna)
  repaid = {"owner_loan_id": loan_id, "status": "repaid"}
  assert (await loans.update_owner_loan(world.ctx, repaid, dry_run=False)).message_sv == "Ange dagen då lånet återbetalades."
  early = await loans.update_owner_loan(world.ctx, {**repaid, "repaid_on": "2026-02-28"}, dry_run=False)
  assert (early.code, early.message_sv) == ("BOLAGET_DATES_INVALID", "Återbetalningsdagen kan inte ligga före startdagen.")


class TestGenerateKu20File:
  @pytest.fixture
  def readable(self, year: World, insiders_of: Any, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    insiders_of(holders={year.anna: Decimal(60)})
    answers(monkeypatch, ku31, "company_identity", {"name": "Exempel AB", "org_number": "5560160680"})
    numbers = {year.anna: ANNAS_NUMBER}

    async def load_full_personnummer(_session: Any, _company_id: Any, party_ids: Sequence[str]) -> dict[str, str]:
      return {party_id: number for party_id, number in numbers.items() if party_id in party_ids}

    monkeypatch.setattr(people, "load_full_personnummer", load_full_personnummer)
    return numbers

  async def paid(self, year: World) -> None:
    await year.run("UPDATE ku31_filings SET contact_name = 'Anna Ek', contact_phone = '070', contact_email = 'a@b.se' WHERE company_id = :c")
    await year.interest(await year.loan(year.anna), "8000.75", 2_400)
    await year.interest(await year.loan(year.anna, account="2393"), "0.25", 0)

  async def test_writes_the_file_and_keeps_the_specification_number(self, year: World, readable: dict[str, str]) -> None:
    await self.paid(year)
    outcome = await ku20.generate_ku20_file(year.ctx, 2026)
    assert outcome.ok, outcome
    assert (outcome.data["filename"], outcome.data["recipients"], outcome.data["total_reported"]) == ("KU20_2026_5560160680.xml", 1, 8_001)
    fields = dict(re.findall(r'faltkod="(\d+)">([^<]*)<', outcome.data["xml"]))
    assert fields == {
      "001": "2400",
      "061": "1",
      "203": "2026",
      "503": "8001",
      "570": "1",
      "215": "198001011231",
      "216": "Anna",
      "217": "Ek",
      "201": "165560160680",
      "202": "Exempel AB",
    }
    assert (await ku20.generate_ku20_file(year.ctx, 2026)).data["recipients"] == 1
    assert await ku31.specification_numbers(year.ctx, Ku20SpecificationNumber, 2026, []) == {year.anna: 1}

  async def test_is_refused_while_something_blocks_it(self, year: World, readable: dict[str, str]) -> None:
    refused = await ku20.generate_ku20_file(year.ctx, 2025)
    assert refused.code == "KU20_NOT_READY"
    codes = [b["code"] for b in refused.details["blockers"]]
    assert codes == ["KU20_SCHEMA_YEAR", "KU20_NO_RECIPIENTS", "KU20_CONTACT_MISSING"]

  async def test_an_unreadable_personnummer_is_named_by_its_owner_only(self, year: World, readable: dict[str, str]) -> None:
    await self.paid(year)
    readable.clear()
    refused = await ku20.generate_ku20_file(year.ctx, 2026)
    assert (refused.code, refused.details) == ("KU20_NOT_READY", {"blockers": [{"code": "KU20_PERSONNUMMER_MISSING", "party_id": year.anna}]})
    readable[year.anna] = "19800101-0000"
    invalid = await ku20.generate_ku20_file(year.ctx, 2026)
    assert invalid.details == {"blockers": [{"code": "KU20_IDENTITY_INVALID", "field": "215", "specification_number": 1}]}

  async def test_only_an_owner_or_administrator(self, year: World, readable: dict[str, str]) -> None:
    await self.paid(year)
    await year.run("UPDATE company_members SET role = 'viewer' WHERE company_id = :c")
    refused = await ku20.generate_ku20_file(year.ctx, 2026)
    assert (refused.ok, refused.message_sv) == (False, "Bara ägare och administratörer kan hämta KU20-filen: den innehåller personnummer.")


def _pages(content: bytes) -> list[Any]:
  return list(pypdfium2.PdfDocument(content))


def _text(page: Any) -> str:
  return " ".join(page.get_textpage().get_text_range().split())


async def test_the_documents_lay_out_on_a4_the_special_list_on_its_side(year: World) -> None:
  company: Any = {"name": "Exempel AB", "org_number": "5560160680"}
  view = await load_k10_year(year.ctx, 2026)
  (page,) = _pages(await pdf.render_k10_underlag_pdf({"company": company, "year": view, "owner": view["owners"][0], "generated_at": "2026-10-29"}))
  assert page.get_height() > page.get_width()
  text = _text(page)
  assert "Exempel AB, 556016-0680 Inkomstår 2026" in text
  assert "Utskrivet 2026-10-29 Sida 1 av 1" in text
  row = {"party_name": "Anna Ek", "relation_sv": "Aktieägare", "kind": "loan", "start_date": "2026-03-01", "principal": Decimal(50_000)}
  row |= {"outstanding": Decimal(0), "interest_rate": None, "exception_sv": "Dispens", "exception_note": None, "terms": "Rad.\n" * 5}
  rows = [{**row, "status": "active", "repaid_on": None}] * 20
  pages = _pages(await pdf.render_special_list_pdf({"company": company, "year": 2026, "rows": rows, "generated_at": "2026-10-29"}))
  assert len(pages) > 1
  for number, page in enumerate(pages, 1):
    assert page.get_width() > page.get_height()
    text = _text(page)
    assert "Låntagare Förhållande" in text
    assert f"Sida {number} av {len(pages)}" in text
