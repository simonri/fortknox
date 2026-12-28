"""Ports of src/lib/reports/__tests__/{systemdokumentation,systemdokumentation-pdf-template}.test.ts and
src/app/api/reports/systemdokumentation/__tests__/route.test.ts. The builder reads a facts fixture; the loader reads the company's
rows where the TS had a table-keyed mock."""

from datetime import UTC, datetime
from io import BytesIO
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pypdfium2
import pytest
from api.models.user import User
from api.reports import archive_endpoints, system_rules, systemdokumentation
from api.reports import service as reports_service
from api.reports.systemdokumentation import build_systemdokumentation, load_systemdokumentation_facts
from api.reports.systemdokumentation_pdf import render_systemdokumentation_pdf
from api.settings import settings
from api.tests.reports.conftest import Books, pdf_text
from sqlalchemy import text

DOCUMENT = "/reports/systemdokumentation"

SETTINGS = {
  "entity_type": "aktiebolag",
  "accounting_method": "accrual",
  "moms_period": "quarterly",
  "vat_registered": True,
  "pays_salaries": False,
  "fiscal_year_start_month": 1,
  "bookkeeping_locked_through": "2026-03-31",
  "auto_lock_period_days": None,
  "default_voucher_series_per_source_type": {"invoice_created": "B", "salary_payment": "K"},
  "voucher_series_labels": {"K": "Löner"},
  "ore_rounding": False,
  "dimensions_enabled": True,
}
COLLECTIONS = {
  "display_name": "Acme Inkasso",
  "state": "active",
  "minimum_amount": 250,
  "default_start_step": "reminder",
  "reminder_fee_terms_since": "2025-01-01",
  "late_interest_percent": None,
  "late_interest_agreed_since": None,
  "clearing_account": "1689",
  "payout_account": "1930",
  "auto_book_collected_payments": False,
  "auto_book_settlements": False,
}


def facts(settings: dict[str, Any] | None = SETTINGS, **overrides: Any) -> dict[str, Any]:
  key = {"name": "Claude → bokföring", "key_prefix": "gnubok_sk_ab12", "user_id": "u-owner", "scopes": ["bookkeeping:write", "reports:read"]}
  account = {"account_name": "Konto", "sru_code": None}
  cash = {"source": "manual", "enabled": True}
  return {
    "company": {"name": "Test AB", "org_number": "5560000000", "accounting_framework": "k2"},
    "settings": settings,
    "period": {
      "id": "p1",
      "name": "Räkenskapsår 2026",
      "period_start": "2026-01-01",
      "period_end": "2026-12-31",
      "is_closed": False,
      "locked_at": None,
    },
    "accounts": [{"account_number": number, "account_class": int(number[0]), **account} for number in ("1930", "2440", "2641", "3001")],
    "sequences": [{"voucher_series": "B", "last_number": 12}, {"voucher_series": "A", "last_number": 340}],
    "cash_accounts": [
      {**cash, "name": "Företagskonto", "ledger_account": "1930", "voucher_series": None, "source": "enable_banking"},
      {**cash, "name": "Sparkonto", "ledger_account": "1940", "voucher_series": "F"},
      {**cash, "name": "Gammalt konto", "ledger_account": "1950", "voucher_series": "G", "enabled": False},
    ],
    "members": [
      {"user_id": "u-member", "role": "member", "joined_at": "2026-02-01T00:00:00Z"},
      {"user_id": "u-owner", "role": "owner", "joined_at": "2026-01-01T00:00:00Z"},
    ],
    "api_keys": [{**key, "created_at": "2026-03-01T00:00:00Z", "last_used_at": None, "unattended_commit_limit": 5000}],
    "dimensions": ["Kostnadsställe", "Projekt"],
    "connections": {"bank", "skatteverket", "stripe"},
    "labels": {"u-owner": "anna@example.se", "u-member": "Bo Bokförare"},
    "env": {
      "app_name": "Fortknox",
      "app_url": "https://app.example",
      "hosted": True,
      "mfa_required": True,
      "app_version": "abc1234",
      "generated_at": "2026-09-25T10:00:00.000Z",
    },
    **overrides,
  }


def regler(report: dict[str, Any]) -> dict[str, str]:
  return {rule["rubrik"]: rule["text"] for rule in report["behandlingsregler"]}


def listed(report: dict[str, Any]) -> list[str]:
  return [row["source_type"] for row in report["verifikationsserier"]["per_source_type"]]


class TestBuild:
  def test_describes_company_period_and_kontoplan_from_the_facts(self) -> None:
    r = build_systemdokumentation(facts())
    company = {"name": "Test AB", "entity_type": "aktiebolag", "accounting_method": "accrual", "accounting_framework": "k2", "vat_registered": True}
    assert {key: r["company"][key] for key in company} == company
    period = {"start": "2026-01-01", "end": "2026-12-31", "is_closed": False, "locked_at": None}
    assert r["period"] == {"id": "p1", "name": "Räkenskapsår 2026", **period}
    assert len(r["kontoplan"]["accounts"]) == 4
    assert [(row["account_class"], row["count"]) for row in r["kontoplan"]["class_summary"]] == [(1, 1), (2, 2), (3, 1)]
    assert r["app_version"] == "abc1234"
    assert r["system"] == {"name": "Fortknox", "url": "https://app.example", "hosted": True}

  def test_resolves_the_series_per_source_type_through_the_company_map(self) -> None:
    """And names custom letters with the company's label."""
    rows = {row.pop("source_type"): row for row in build_systemdokumentation(facts())["verifikationsserier"]["per_source_type"]}
    assert rows["invoice_created"] == {"series": "B", "series_label": "Kundfakturor", "label": "Kundfaktura"}
    assert (rows["salary_payment"]["series"], rows["salary_payment"]["series_label"]) == ("K", "Löner")
    assert (rows["manual"]["series"], rows["manual"]["series_label"]) == ("A", "Redovisning")
    assert rows["supplier_invoice_registered"]["series"] == "A"

  def test_lists_series_overrides_of_enabled_cash_accounts_and_the_years_sequences_in_series_order(self) -> None:
    serier = build_systemdokumentation(facts())["verifikationsserier"]
    assert serier["cash_account_overrides"] == [{"account_name": "Sparkonto", "ledger_account": "1940", "series": "F", "series_label": "Kassa"}]
    assert serier["sequences"] == [
      {"series": "A", "series_label": "Redovisning", "last_number": 340},
      {"series": "B", "series_label": "Kundfakturor", "last_number": 12},
    ]
    assert serier["ordning"] == system_rules.VOUCHER_SERIES_RULES["ordning"]

  def test_marks_delsystem_and_integrations_active_from_connections_and_settings(self) -> None:
    r = build_systemdokumentation(facts())
    active = {d["key"]: d["active"] for d in r["delsystem"]}
    expected = {"bank": True, "stripe": True, "webbutik": False, "loner": False, "moms": True, "dimensioner": True, "kundfakturering": True}
    assert {key: active[key] for key in expected} == expected
    assert "Kostnadsställe, Projekt" in next(d["description"] for d in r["delsystem"] if d["key"] == "dimensioner")
    integrations = {i["key"]: i["active"] for i in r["integrationer"]}
    expected = {"enable_banking": True, "skatteverket": True, "stripe": True, "peppol": False, "shopify": False, "ai": True, "riksbanken": True}
    assert {key: integrations[key] for key in expected} == expected

  def test_documents_a_collections_connection_and_its_rules_only_when_the_company_has_one(self) -> None:
    without = build_systemdokumentation(facts())
    assert "collections" not in {i["key"] for i in without["integrationer"]}
    assert "Påminnelser och inkasso" not in regler(without)
    r = build_systemdokumentation(facts(collections=COLLECTIONS))
    integration = next(i for i in r["integrationer"] if i["key"] == "collections")
    assert (integration["label"], integration["active"]) == ("Påminnelser och inkasso (Acme Inkasso, via Fortknox Connect)", True)
    rule = regler(r)["Påminnelser och inkasso"]
    for part in (
      *("från 250 kr", "från och med 2025-01-01", "Dröjsmålsränta enligt räntelagen.", "konto 1689"),
      *("efter att en användare har godkänt varje bokföring", "kan inte makuleras med en vanlig storno", "betalningsunderlag"),
      *("bokföras om under Avräkningar", "inte är en dubblett", "Bankraden för en bokförd utbetalning", "på det bankkonto utbetalningen bokförs mot"),
      *("anger vilken verifikation det ersätter", "banken inte visar en obokförd inbetalning", "Bara en person godkänner en överlämning"),
      "skickar Fortknox inga egna påminnelser och bokför inga egna påminnelseavgifter",
    ):
      assert part in rule, part
    # One sentence follows another in the order the TS wrote them.
    order = ("Fakturor lämnas", "Fakturans status", "Påminnelseavgift begärs", "Dröjsmålsränta", "Inbetalningar som", "Varje inbetalning som inkassobolaget")
    order += ("återvunnen kundförlust", "Bankraden", "Ändringar av reglerna")
    assert [rule.index(part) for part in order] == sorted(rule.index(part) for part in order)

  def test_words_the_collections_settings_that_are_on(self) -> None:
    changed = {"default_start_step": "collection", "reminder_fee_terms_since": None, "late_interest_percent": 12.5, "late_interest_agreed_since": "2026-02-01"}
    rule = regler(build_systemdokumentation(facts(collections={**COLLECTIONS, **changed, "auto_book_settlements": True, "minimum_amount": 1250.5})))
    for part in ("från 1\u00a0250,5 kr; första steget är inkassokrav", "Ingen påminnelseavgift begärs", "delvis automatiskt"):
      assert part in rule["Påminnelser och inkasso"], part
    assert (
      "Avtalad dröjsmålsränta 12,5 procent för företagskunder på fakturor från och med 2026-02-01; annars räntelagens ränta." in rule["Påminnelser och inkasso"]
    )

  def test_describes_stripe_as_a_feed_the_user_books_never_as_automatic_booking(self) -> None:
    r = build_systemdokumentation(facts())
    stripe = next(d for d in r["delsystem"] if d["key"] == "stripe")
    assert "bokförs när användaren godkänner dem" in stripe["description"]
    assert "aldrig båda" in stripe["description"]
    assert "Utbetalning: debet 1930, kredit 1686" in stripe["kontering"]
    assert "Stripe" not in regler(r)["Maskinell och automatisk bokföring"]

  def test_carries_the_shared_behandlingsregler_and_the_companys_rounding_and_lock_settings(self) -> None:
    r = build_systemdokumentation(facts())
    by_title = regler(r)
    assert by_title["Öresavrundning på leverantörsfakturor"] == system_rules.SUPPLIER_INVOICE_ROUNDING_RULES["val"]
    assert "avstängd" in by_title["Öresavrundning på kundfakturor"]
    assert by_title["Bokslut enligt kontantmetoden"] == system_rules.KONTANTMETOD_CUTOFF_RULES
    assert "Ingen vändning bokförs." in by_title["Bokslut enligt kontantmetoden"]
    assert "Automatisk låsning" not in by_title
    assert r["rattelse_och_las"]["lock_date"] == "2026-03-31"
    by_title = regler(build_systemdokumentation(facts({**SETTINGS, "ore_rounding": True, "auto_lock_period_days": 45})))
    assert "3740" in by_title["Öresavrundning på kundfakturor"]
    assert by_title["Automatisk låsning"] == "Låsdatumet flyttas fram automatiskt 45 dagar efter varje kalendermånads slut."

  def test_describes_the_eu_goods_registration_rule_for_a_cash_method_company_only(self) -> None:
    rubrik = "Varor från annat EU-land, kontantmetoden"
    assert rubrik not in regler(build_systemdokumentation(facts()))
    rule = regler(build_systemdokumentation(facts({**SETTINGS, "accounting_method": "cash"})))[rubrik]
    assert rule == system_rules.KONTANTMETOD_EU_GOODS_RULE
    assert "ML 7 kap. 26 och 40 §§" in rule

  @pytest.mark.parametrize("method", ["accrual", "cash"])
  def test_describes_the_eu_goods_registration_date_for_every_company(self, method: str) -> None:
    rule = regler(build_systemdokumentation(facts({**SETTINGS, "accounting_method": method})))["Varor från annat EU-land, registreringsdatum"]
    assert rule == system_rules.EU_GOODS_REGISTRATION_DATE_RULE
    assert "senast den 15:e i månaden efter" in rule
    assert "ML 7 kap. 12, 26 och 40 §§" in rule

  def test_describes_the_kontantmetoden_part_payment_rule_while_its_switch_is_on_or_once_it_booked(self) -> None:
    rubrik, cash = "Delbetalningar, kontantmetoden", {**SETTINGS, "accounting_method": "cash"}
    on, used = {"switches": {"cash_partial_payments"}, "vouchers": set()}, {"switches": set(), "vouchers": {"cash_partial_payments"}}
    assert rubrik not in regler(build_systemdokumentation(facts(cash)))
    # Only a cash-method company books by it; one that has keeps the description.
    assert rubrik not in regler(build_systemdokumentation(facts(switched_rules=on)))
    assert regler(build_systemdokumentation(facts(switched_rules=used)))[rubrik] == system_rules.CASH_PARTIAL_PAYMENT_RULE
    rule = regler(build_systemdokumentation(facts(cash, switched_rules=on)))[rubrik]
    assert rule == system_rules.CASH_PARTIAL_PAYMENT_RULE
    for part in ("i proportion till det inbetalda beloppet", "utländsk valuta", "skattereduktion för grön teknik", "bankmatchning eller med API-nyckel"):
      assert part in rule

  def test_lists_the_series_of_the_collections_payout_and_kundforlust_while_switched_on_or_once_booked(self) -> None:
    dark = listed(build_systemdokumentation(facts()))
    assert not {"collection_settlement", "customer_loss"} & set(dark)
    assert "invoice_cash_payment" in dark
    switched = listed(build_systemdokumentation(facts(switched_rules={"switches": {"collection_settlement", "customer_loss"}, "vouchers": set()})))
    assert {"collection_settlement", "customer_loss"} <= set(switched)
    for used, other in (("collection_settlement", "customer_loss"), ("customer_loss", "collection_settlement")):
      types = listed(build_systemdokumentation(facts(switched_rules={"switches": set(), "vouchers": {used}})))
      assert used in types
      assert other not in types

  def test_describes_kvittning_and_lists_its_series_while_switched_on_or_once_booked(self) -> None:
    dark = build_systemdokumentation(facts(switched_rules={"switches": set(), "vouchers": set()}))
    assert "counterparty_setoff" not in listed(dark)
    assert "Kvittning" not in regler(dark)
    for rule in ({"switches": {"counterparty_setoff"}, "vouchers": set()}, {"switches": set(), "vouchers": {"counterparty_setoff"}}):
      r = build_systemdokumentation(facts(switched_rules=rule))
      assert "counterparty_setoff" in listed(r)
      assert regler(r)["Kvittning"] == system_rules.COUNTERPARTY_SETOFF_RULE

  def test_words_the_semesterloneskuld_after_the_booking_method_and_the_day_value(self) -> None:
    paying = {**SETTINGS, "pays_salaries": True}
    accrual = regler(build_systemdokumentation(facts(paying)))["Semesterlöneskuld"]
    assert accrual.startswith("Vid varje bokförd lönekörning bokförs en semesteravsättning")
    assert "månadslönen delad med 21" in accrual
    changed = {"salary_vacation_liability_method": "remeasure", "salary_calculation_policy": {"vacation_day_value": "percent_4_6"}}
    remeasure = regler(build_systemdokumentation(facts({**paying, **changed})))["Semesterlöneskuld"]
    assert remeasure.startswith("Vid varje bokförd lönekörning bokförs semesterlöneskulden till sitt beräknade värde")
    assert "4,6 procent av månadslönen" in remeasure
    assert "  " not in accrual + remeasure
    assert "Semesterlöneskuld" not in regler(build_systemdokumentation(facts()))

  def test_lists_members_by_role_with_labels_and_api_keys_with_scope_labels_and_the_cap(self) -> None:
    access = build_systemdokumentation(facts())["behorigheter"]
    assert access["mfa_required"] is True
    assert [(m["role"], m["label"]) for m in access["members"]] == [("owner", "anna@example.se"), ("member", "Bo Bokförare")]
    [key] = access["api_keys"]
    assert (key["name"], key["owner_label"], key["unattended_commit_limit"]) == ("Claude → bokföring", "anna@example.se", 5000)
    assert key["scopes"] == ["Bokföring: skriv", "Rapporter: läs"]

  def test_falls_back_to_defaults_when_the_company_has_no_settings_row(self) -> None:
    r = build_systemdokumentation(facts(None, api_keys=[], members=[], labels={}))
    assert r["company"]["accounting_method"] is None
    assert {row["series"] for row in r["verifikationsserier"]["per_source_type"]} == {"A"}
    assert r["rattelse_och_las"]["lock_date"] is None
    assert r["behorigheter"]["api_keys"] == []


async def load(books: Books, **options: Any) -> dict[str, Any]:
  loaded = await load_systemdokumentation_facts(books.session, books.company_id, str(books.period_id), **options)
  assert loaded is not None
  return loaded


async def rename(books: Books, table: str) -> None:
  await books.session.execute(text(f"ALTER TABLE {table} RENAME TO away"))


@pytest.mark.asyncio
class TestLoad:
  async def test_returns_none_when_the_period_does_not_belong_to_the_company(self, books: Books) -> None:
    assert await load_systemdokumentation_facts(books.session, books.company_id, str(uuid4())) is None

  async def test_derives_connections_from_the_side_tables_and_tolerates_one_that_fails(self, books: Books, user: User) -> None:
    await books.session.execute(text("UPDATE companies SET accounting_framework = 'k3' WHERE id = :c"), {"c": books.company_id})
    await books.insert("cash_accounts", name="Bank", ledger_account="1932", source="enable_banking", currency="SEK", enabled=True)
    await books.insert("voucher_sequences", fiscal_period_id=books.period_id, voucher_series="A", last_number=3)
    await books.insert("extension_data", extension_id="cloud-backup", key="settings", value={})
    key = {"key_prefix": "gnubok_sk_x", "scopes": None}
    await books.insert("api_keys", name="Vår nyckel", key_hash="a", **key)
    await books.insert("api_keys", name="Återkallad", key_hash="b", revoked_at="2026-01-03T00:00:00+00:00", **key)
    await books.insert("api_keys", name="En annan klients", key_hash="c", **{**key, "company_id": None})
    await books.insert("api_keys", name="Någon annans", key_hash="d", **{**key, "user_id": uuid4()})
    await rename(books, "skatteverket_company_connections")
    loaded = await load(books, app_version="v1", now=datetime(2026, 9, 25, 10, tzinfo=UTC))
    assert loaded["company"]["accounting_framework"] == "k3"
    assert loaded["connections"] == {"bank", "cloud_backup"}
    assert loaded["collections"] is None
    assert loaded["sequences"] == [{"voucher_series": "A", "last_number": 3}]
    assert [key["name"] for key in loaded["api_keys"]] == ["Vår nyckel"]
    assert loaded["labels"] == {str(user.id): user.email}
    assert (loaded["env"]["app_version"], loaded["env"]["generated_at"], loaded["env"]["app_name"]) == ("v1", "2026-09-25T10:00:00.000Z", "Fortknox")
    assert build_systemdokumentation(loaded)["behorigheter"]["members"][0]["label"] == user.email

  async def test_reads_the_switches_and_whether_the_books_hold_vouchers_only_a_switched_rule_writes(
    self, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await books.verifikat("2026-05-01", source_type="customer_loss", status="draft")
    await books.verifikat("2026-05-01", source_type="invoice_cash_payment", description="Kundbetalning (kontantmetoden)")
    assert (await load(books))["switched_rules"] == {"switches": set(), "vouchers": set()}
    every = {"cash_partial_payments", "collection_settlement", "customer_loss", "counterparty_setoff"}
    for name in ("cash_partial_payments_enabled", "customer_loss_enabled", "counterparty_setoff_enabled", "_collections_enabled"):
      monkeypatch.setattr(systemdokumentation, name, lambda: True)
    for source_type in ("customer_loss", "collection_settlement", "counterparty_setoff"):
      await books.verifikat("2026-05-02", source_type=source_type)
    await books.verifikat("2026-05-02", source_type="invoice_cash_payment", description="Kontant delbetalning kundfaktura 7")
    assert (await load(books))["switched_rules"] == {"switches": every, "vouchers": every}

  @pytest.mark.parametrize(("table", "what"), [("journal_entries", "verifikationer"), ("company_members", "medlemmar")])
  async def test_refuses_the_document_when_a_required_read_fails(self, books: Books, table: str, what: str) -> None:
    """A used series left out, or an empty access section, would be wrong, not degraded."""
    await rename(books, table)
    with pytest.raises(RuntimeError, match=f"Kunde inte hämta {what}"):
      await load(books)

  async def test_reads_mfa_and_self_hosted_from_the_flags(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "REQUIRE_MFA", "true")
    monkeypatch.setattr(systemdokumentation, "is_self_hosted", lambda: False)
    env = (await load(books))["env"]
    assert (env["mfa_required"], env["hosted"]) == (True, True)
    monkeypatch.setattr(systemdokumentation, "is_self_hosted", lambda: True)
    assert (await load(books))["env"]["hosted"] is False


@pytest.mark.asyncio
class TestPdf:
  async def test_renders_a_multi_page_pdf_from_a_full_report(self) -> None:
    numbers = [str(1000 + i * 55) for i in range(140)]
    accounts = [
      {"account_number": n, "account_name": f"Konto {n} med ett långt namn", "account_class": int(n[0]), "sru_code": "7281" if i % 3 == 0 else None}
      for i, n in enumerate(numbers)
    ]
    stored = {**SETTINGS, "accounting_method": "cash", "moms_period": "yearly", "pays_salaries": True, "auto_lock_period_days": 40}
    body = await render_systemdokumentation_pdf(build_systemdokumentation(facts(stored, accounts=accounts)))
    document = pypdfium2.PdfDocument(BytesIO(body))
    assert len(document) > 2
    printed = " ".join(" ".join(page.get_textpage().get_text_bounded() for page in document).split())
    for part in (
      *("Räkenskapsår 2026 (2026-01-01 till 2026-12-31)", "2026-09-25 12:00:00", "Kontantmetoden", "Registrerad, Helår", "Org.nr: 556000-0000"),
      *(
        "140 aktiva konton",
        "Serie A Redovisning: A1 till A340",
        "Sparkonto (1940): serie F Kassa",
        "flyttas automatiskt 40 dagar",
        "5 000,00 kr",
        "Claude -> bokföring",
      ),
      *("Finns i programmet men används inte av företaget: Webbutiker", "Bilaga A. Kontoplan", f"Konto {numbers[-1]} med ett långt namn"),
      f"Sida 1 av {len(document)}",
    ):
      assert part in printed, part

  async def test_renders_an_empty_company_without_failing(self) -> None:
    empty: dict[str, Any] = {key: [] for key in ("accounts", "sequences", "cash_accounts", "members", "api_keys", "dimensions")}
    body = await render_systemdokumentation_pdf(build_systemdokumentation(facts(None, **empty, connections=set(), labels={})))
    assert body.startswith(b"%PDF-")


@pytest.fixture
def generate(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  read = AsyncMock(wraps=systemdokumentation.generate_systemdokumentation)
  monkeypatch.setattr(systemdokumentation, "generate_systemdokumentation", read)
  return read


@pytest.mark.asyncio
class TestRoute:
  async def test_401_without_a_session(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.get(DOCUMENT, params={"period_id": str(uuid4())})).status_code == 401

  async def test_400s_a_missing_or_malformed_period_id_and_an_unknown_format(self, client: httpx.AsyncClient, books: Books, generate: AsyncMock) -> None:
    for params in ({}, {"period_id": "nope"}, {"period_id": str(books.period_id), "format": "xlsx"}):
      assert (await client.get(DOCUMENT, params=params)).status_code == 400
    generate.assert_not_awaited()

  async def test_returns_the_json_report_private_and_uncached_and_dates_the_running_build(
    self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    record = AsyncMock()
    monkeypatch.setattr(archive_endpoints, "record_running_release", record)
    monkeypatch.setattr(reports_service, "current_app_version", lambda: "abc1234")
    res = await client.get(DOCUMENT, params={"period_id": str(books.period_id)})
    assert (res.status_code, res.headers["Cache-Control"]) == (200, "private, no-store")
    data = res.json()["data"]
    assert (data["period"]["id"], data["app_version"]) == (str(books.period_id), "abc1234")
    record.assert_awaited_once_with()

  async def test_404s_when_the_period_is_not_the_companys(self, client: httpx.AsyncClient, books: Books) -> None:
    res = await client.get(DOCUMENT, params={"period_id": str(uuid4())})
    assert (res.status_code, res.json()["error"]["code"]) == (404, "FISCAL_PERIOD_NOT_FOUND")

  async def test_sends_the_pdf_as_an_attachment_named_after_the_company_and_balansdag(self, client: httpx.AsyncClient, books: Books) -> None:
    res = await client.get(DOCUMENT, params={"period_id": str(books.period_id), "format": "pdf"})
    assert (res.status_code, res.headers["Content-Type"], res.headers["Cache-Control"]) == (200, "application/pdf", "private, no-store")
    assert res.headers["Content-Disposition"].startswith("attachment; ")
    assert "systemdokumentation-" in res.headers["Content-Disposition"]
    assert "20261231.pdf" in res.headers["Content-Disposition"]
    assert "Systemdokumentation" in pdf_text(res)

  async def test_500s_with_the_canonical_envelope_when_generation_fails(self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(systemdokumentation, "generate_systemdokumentation", AsyncMock(side_effect=RuntimeError('relation "x" does not exist')))
    res = await client.get(DOCUMENT, params={"period_id": str(books.period_id)})
    assert (res.status_code, res.json()["error"]["code"]) == (500, "REPORT_GENERATION_FAILED")
    assert "relation" not in res.text
