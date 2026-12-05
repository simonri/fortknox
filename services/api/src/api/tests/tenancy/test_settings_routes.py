"""Ports of the settings route tests:

- src/app/api/settings/counterparty-templates/__tests__/route.test.ts (19)
- src/app/api/settings/eu-trade-signal/__tests__/route.test.ts (3)
- src/app/api/settings/ku-signal/__tests__/route.test.ts (5)
- src/app/api/settings/invoice-font/__tests__/route.test.ts (8)
- src/app/api/settings/logo/__tests__/route.test.ts (13)

Rows live in the migrated database and files in the test's own storage folder. Other modules' stubs stand in as
Accounted's vi.mocks did: the counterparty matcher and fetchEntryLines; the file sniffers (detectFileMagic,
detectInvoiceFontFileFormat) are faked with the signatures the TS checks only while they are stubs.
"""

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping import rules_service
from api.bookkeeping.service import CounterpartyTemplateMatch
from api.common.route_context import request_user
from api.companies import settings_endpoints
from api.models.user import User
from api.money import round_ore
from api.settings import settings
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, insert_posted_journal_entry
from api.tests.tenancy.conftest import fake_while_stubbed, make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def anonymous(app: FastAPI, method: str, url: str, **kwargs: Any) -> httpx.Response:
  override = app.dependency_overrides.pop(request_user)
  try:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
      return await anon.request(method, url, **kwargs)
  finally:
    app.dependency_overrides[request_user] = override


async def viewer(session: AsyncSession, user: User) -> UUID:
  return await make_company(session, user, role="viewer")


# ── /settings/counterparty-templates ─────────────────────────────────────────────────────────────────────────


@dataclass
class Matcher:
  calls: list[tuple[UUID, dict[str, Any]]] = field(default_factory=list)
  result: CounterpartyTemplateMatch | None = None


@pytest.fixture
def matcher(monkeypatch: pytest.MonkeyPatch) -> Matcher:
  fake = Matcher()

  async def find(session: AsyncSession, company_id: UUID, transaction: dict[str, Any]) -> CounterpartyTemplateMatch | None:
    fake.calls.append((company_id, transaction))
    return fake.result

  monkeypatch.setattr(settings_endpoints.bookkeeping, "find_counterparty_template", find)
  return fake


async def insert_counterparty_template(
  session: AsyncSession, company_id: UUID, name: str, *, aliases: list[str] | None = None, is_active: bool = True, template_id: UUID | None = None
) -> UUID:
  template_id = template_id or uuid4()
  await session.execute(
    text("""
      INSERT INTO categorization_templates (id, company_id, counterparty_name, counterparty_aliases, debit_account, credit_account, is_active)
      VALUES (:id, :c, :n, :a, '5611', '1930', :active)
    """),
    {"id": template_id, "c": company_id, "n": name, "a": aliases or [], "active": is_active},
  )
  return template_id


async def counterparty_row(session: AsyncSession, template_id: UUID) -> Any:
  return (await session.execute(text("SELECT * FROM categorization_templates WHERE id = :id"), {"id": template_id})).mappings().one_or_none()


class TestCounterpartyTemplatesGet:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/settings/counterparty-templates")).status_code == 401

  async def test_lists_active_templates_without_a_counterparty_param(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, matcher: Matcher
  ) -> None:
    template_id = await insert_counterparty_template(session, company, "anthropic")
    await insert_counterparty_template(session, company, "gammal", is_active=False)
    response = await client.get("/settings/counterparty-templates")
    assert response.status_code == 200
    assert [t["id"] for t in response.json()["data"]] == [str(template_id)]
    assert matcher.calls == []

  async def test_runs_the_tiered_matcher_against_a_name_probe_in_counterparty_mode(self, client: httpx.AsyncClient, company: UUID, matcher: Matcher) -> None:
    matcher.result = CounterpartyTemplateMatch(
      template={"id": "t1", "counterparty_name": "circle k", "debit_account": "5611", "credit_account": "1930"},
      match_method="exact_normalized",
      confidence=0.9,
    )
    response = await client.get("/settings/counterparty-templates", params={"counterparty": "Circle K"})
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["template"]["debit_account"] == "5611"
    assert data["match_method"] == "exact_normalized"
    assert data["confidence"] == 0.9
    assert matcher.calls[0][1]["description"] == "Circle K"

  async def test_returns_null_data_when_the_matcher_finds_nothing(self, client: httpx.AsyncClient, company: UUID, matcher: Matcher) -> None:
    response = await client.get("/settings/counterparty-templates", params={"counterparty": "Unknown"})
    assert response.status_code == 200
    assert response.json() == {"data": None}

  async def test_rejects_an_oversized_counterparty_name(self, client: httpx.AsyncClient, company: UUID, matcher: Matcher) -> None:
    response = await client.get("/settings/counterparty-templates", params={"counterparty": "a" * 201})
    assert response.status_code == 400
    assert matcher.calls == []

  async def test_lists_every_active_template_past_the_1000_row_page_id_breaking_occurrence_ties(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, matcher: Matcher
  ) -> None:
    # #58 (1000-row cap): one company holds 1,527 active templates; the list ended at PostgREST's first 1,000.
    await session.execute(
      text("""
        INSERT INTO categorization_templates (id, company_id, counterparty_name, debit_account, credit_account, occurrence_count)
        SELECT gen_random_uuid(), :c, 'leverantor ' || i, '5611', '1930', 1 FROM generate_series(0, 1199) AS i
      """),
      {"c": company},
    )
    response = await client.get("/settings/counterparty-templates")
    assert response.status_code == 200
    ids = [t["id"] for t in response.json()["data"]]
    assert len(ids) == 1200
    assert ids == sorted(ids)

  async def test_answers_500_when_the_list_cannot_be_read(
    self, client: httpx.AsyncClient, company: UUID, matcher: Matcher, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    real_text = settings_endpoints.text
    monkeypatch.setattr(
      settings_endpoints,
      "text",
      lambda sql: real_text("SELECT boom FROM categorization_templates" if sql.startswith("SELECT * FROM categorization_templates") else sql),
    )
    assert (await client.get("/settings/counterparty-templates")).status_code == 500


class TestCounterpartyTemplatesDelete:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "DELETE", "/settings/counterparty-templates", json={"id": str(uuid4())})).status_code == 401

  async def test_returns_403_for_a_viewer_without_write_permission(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await viewer(session, user)
    template_id = await insert_counterparty_template(session, company_id, "anthropic")
    response = await client.request("DELETE", "/settings/counterparty-templates", json={"id": str(template_id)})
    assert response.status_code == 403
    assert (await counterparty_row(session, template_id))["is_active"] is True

  async def test_soft_deletes_the_template_on_the_happy_path(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    template_id = await insert_counterparty_template(session, company, "anthropic")
    response = await client.request("DELETE", "/settings/counterparty-templates", json={"id": str(template_id)})
    assert response.status_code == 200
    assert response.json() == {"data": {"success": True}}
    assert (await counterparty_row(session, template_id))["is_active"] is False


TEMPLATE_ID = UUID("11111111-1111-4111-8111-111111111111")
TWIN_ID = UUID("22222222-2222-4222-8222-222222222222")
EXISTING_NAME = "spotify ab stockholm 4471"


async def existing(session: AsyncSession, company_id: UUID) -> UUID:
  return await insert_counterparty_template(session, company_id, EXISTING_NAME, aliases=["spotify ab stockholm 4471 kortköp"], template_id=TEMPLATE_ID)


def rename(client: httpx.AsyncClient, name: str) -> Any:
  return client.patch("/settings/counterparty-templates", json={"id": str(TEMPLATE_ID), "counterparty_name": name})


class TestCounterpartyTemplatesRename:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    response = await anonymous(app, "PATCH", "/settings/counterparty-templates", json={"id": str(TEMPLATE_ID), "counterparty_name": "Spotify"})
    assert response.status_code == 401

  async def test_returns_403_for_a_viewer_without_write_permission(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await existing(session, await viewer(session, user))
    assert (await rename(client, "Spotify")).status_code == 403

  async def test_returns_400_for_an_empty_name(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await existing(session, company)
    assert (await rename(client, "   ")).status_code == 400
    assert (await counterparty_row(session, TEMPLATE_ID))["counterparty_name"] == EXISTING_NAME

  async def test_returns_400_for_a_name_that_is_too_long(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await rename(client, "a" * 101)).status_code == 400

  async def test_returns_400_for_a_one_character_name(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await existing(session, company)
    response = await rename(client, "S")
    assert response.status_code == 400
    assert response.json()["error"]["message"] == "Namnet måste vara minst två tecken"
    assert (await counterparty_row(session, TEMPLATE_ID))["counterparty_name"] == EXISTING_NAME

  async def test_returns_404_when_the_template_is_not_in_the_active_company(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    other = await make_company(session, user, active=False)
    await existing(session, other)
    response = await rename(client, "Spotify")
    assert response.status_code == 404
    assert (await counterparty_row(session, TEMPLATE_ID))["counterparty_name"] == EXISTING_NAME

  async def test_returns_409_when_another_active_template_already_has_the_name(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await existing(session, company)
    await insert_counterparty_template(session, company, "spotify", template_id=TWIN_ID)
    response = await rename(client, "Spotify")
    assert response.status_code == 409
    assert response.json()["error"]["message"] == "Det finns redan en mall med det här namnet"
    assert (await counterparty_row(session, TEMPLATE_ID))["counterparty_name"] == EXISTING_NAME

  async def test_removes_a_soft_deleted_twin_instead_of_refusing_the_rename(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await existing(session, company)
    await insert_counterparty_template(session, company, "spotify", template_id=TWIN_ID, is_active=False)
    response = await rename(client, "Spotify")
    assert response.status_code == 200
    assert await counterparty_row(session, TWIN_ID) is None
    assert (await counterparty_row(session, TEMPLATE_ID))["counterparty_name"] == "spotify"

  async def test_renames_lowercases_the_key_and_keeps_the_old_name_as_an_alias(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await existing(session, company)
    response = await rename(client, "  Spotify  ")
    assert response.status_code == 200
    assert response.json()["data"]["counterparty_name"] == "spotify"
    row = await counterparty_row(session, TEMPLATE_ID)
    assert row["counterparty_name"] == "spotify"
    assert "spotify ab stockholm 4471" in row["counterparty_aliases"]
    assert "spotify ab stockholm 4471 kortköp" in row["counterparty_aliases"]

  async def test_returns_409_when_the_update_loses_the_race_on_the_unique_name(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await existing(session, company)
    real_text = rules_service.text

    def racing(sql: str) -> Any:
      # The twin appears between the check and the update: the unique index rejects the new name.
      if sql.startswith("UPDATE categorization_templates SET counterparty_name"):
        twin = "INSERT INTO categorization_templates (company_id, counterparty_name, debit_account, credit_account) VALUES (:c, :n, '5611', '1930')"
        sql = f"WITH twin AS ({twin}) {sql}"
      return real_text(sql)

    monkeypatch.setattr(rules_service, "text", racing)
    response = await rename(client, "Spotify")
    assert response.status_code == 409

  async def test_is_a_no_op_when_the_name_is_unchanged(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await existing(session, company)
    before = await counterparty_row(session, TEMPLATE_ID)
    response = await rename(client, "Spotify AB Stockholm 4471")
    assert response.status_code == 200
    assert dict(await counterparty_row(session, TEMPLATE_ID)) == dict(before)


# ── /settings/eu-trade-signal and /settings/ku-signal ────────────────────────────────────────────────────────

EU_TRADE_PURCHASE_RUTOR = ("ruta20", "ruta21", "ruta37")
EU_TRADE_SALES_RUTOR = ("ruta35", "ruta38", "ruta39")
EMPTY_RUTOR = {f"ruta{n:02d}": 0 for n in (5, 6, 7, 8, 10, 11, 12, 20, 21, 22, 23, 24, 30, 31, 32, 35, 36, 37, 38, 39, 40, 41, 42, 48, 49, 50, 60, 61, 62)}


def eu_trade_in_rutor(rutor: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
  """lib/reports/eu-trade.ts euTradeInRutor (reports' stub): the EU-trade boxes that carry an amount."""

  def boxes(keys: tuple[str, ...]) -> list[dict[str, Any]]:
    return [{"ruta": key[4:], "amount": rutor[key]} for key in keys if (rutor.get(key) or 0) != 0]

  return {"purchases": boxes(EU_TRADE_PURCHASE_RUTOR), "sales": boxes(EU_TRADE_SALES_RUTOR)}


@dataclass
class VatLedger:
  calls: list[tuple[Any, ...]] = field(default_factory=list)
  rutor: dict[str, Any] = field(default_factory=lambda: dict(EMPTY_RUTOR))


@pytest.fixture
def vat_ledger(monkeypatch: pytest.MonkeyPatch) -> VatLedger:
  """loadVatDeclarationLedger as the TS mocked it; euTradeInRutor faked only while it is reports' stub."""
  fake = VatLedger()

  async def load(_session: AsyncSession, company_id: Any, start: str, end: str) -> dict[str, Any]:
    fake.calls.append((company_id, start, end))
    return {"rutor": fake.rutor}

  monkeypatch.setattr(settings_endpoints.reports, "load_vat_declaration_ledger", load)
  fake_while_stubbed(monkeypatch, settings_endpoints.reports, "eu_trade_in_rutor", eu_trade_in_rutor, {})
  return fake


@pytest.mark.parametrize(
  ("today", "since"),
  [
    # new Date('2026-05-31T00:00:00Z'); setUTCMonth(-15 months) rolls 31 February 2025 forward to 3 March 2025.
    ("2026-05-31", "2025-03-03"),
    ("2026-11-15", "2025-08-15"),
    ("2026-03-31", "2024-12-31"),
  ],
)
async def test_the_signal_window_starts_where_set_utc_month_puts_it(today: str, since: str) -> None:
  assert settings_endpoints.lookback_since(today) == since


class TestEuTradeSignal:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/settings/eu-trade-signal")).status_code == 401

  async def test_reports_eu_sales_from_rutor_35_38_39(self, client: httpx.AsyncClient, company: UUID, vat_ledger: VatLedger) -> None:
    vat_ledger.rutor = {**EMPTY_RUTOR, "ruta39": 1200}
    response = await client.get("/settings/eu-trade-signal")
    assert response.status_code == 200
    assert response.json() == {"data": {"has_eu_sales": True, "has_eu_purchases": False, "eu_trade_rutor": [{"ruta": "39", "amount": 1200}]}}
    # Scoped to the active company, from 15 months back to today.
    [(company_id, since, until)] = vat_ledger.calls
    assert company_id == company
    assert since < until

  async def test_reports_eu_purchases_from_rutor_20_21_37_and_not_purchases_outside_the_eu_ruta_22(
    self, client: httpx.AsyncClient, company: UUID, vat_ledger: VatLedger
  ) -> None:
    vat_ledger.rutor = {**EMPTY_RUTOR, "ruta21": 448.41, "ruta22": 16061.04}
    response = await client.get("/settings/eu-trade-signal")
    assert response.status_code == 200
    assert response.json() == {"data": {"has_eu_sales": False, "has_eu_purchases": True, "eu_trade_rutor": [{"ruta": "21", "amount": 448.41}]}}

  async def test_reports_no_eu_trade_when_only_non_eu_boxes_carry_amounts(self, client: httpx.AsyncClient, company: UUID, vat_ledger: VatLedger) -> None:
    vat_ledger.rutor = {**EMPTY_RUTOR, "ruta22": 500, "ruta36": 900}
    response = await client.get("/settings/eu-trade-signal")
    assert response.status_code == 200
    assert response.json() == {"data": {"has_eu_sales": False, "has_eu_purchases": False, "eu_trade_rutor": []}}


async def set_settings_form(session: AsyncSession, company_id: UUID, user: User, entity_type: str) -> None:
  await session.execute(
    text("INSERT INTO company_settings (company_id, user_id, entity_type) VALUES (:c, :u, :e)"), {"c": company_id, "u": user.id, "e": entity_type}
  )


def is_owner_loan_interest_account(account_number: str) -> bool:
  """lib/tax/ku-signal.ts isOwnerLoanInterestAccount (tax's stub): 8400-8429 without 8422 and 8423."""
  return re.fullmatch(r"84[0-2]\d", account_number) is not None and account_number not in ("8422", "8423")


def ku_signal_triggers(lines: list[dict[str, Any]], excluded: Any = frozenset()) -> list[dict[str, Any]]:
  """lib/tax/ku-signal.ts kuSignalTriggers (tax's stub; its own unit test is tax's), as the route test relies on it."""
  by_entry: dict[str, list[dict[str, Any]]] = {}
  for line in lines:
    if line["journal_entry_id"] not in excluded:
      by_entry.setdefault(line["journal_entry_id"], []).append(line)
  interest_by_year: dict[int, dict[str, Any]] = {}
  dividend_debit = dividend_credit = Decimal(0)
  for group in by_entry.values():
    for line in group:
      if line["account_number"] == "2898":
        dividend_debit += line["debit_amount"]
        dividend_credit += line["credit_amount"]
    loans = [line for line in group if line["account_number"] in ("2393", "2893")]
    interest = [line for line in group if is_owner_loan_interest_account(line["account_number"])]
    if not loans or not interest:
      continue
    bucket = interest_by_year.setdefault(int(group[0]["entry_date"][:4]), {"amount": Decimal(0), "interest": set(), "loans": set()})
    for line in interest:
      bucket["amount"] += line["debit_amount"] - line["credit_amount"]
      bucket["interest"].add(line["account_number"])
    bucket["loans"].update(line["account_number"] for line in loans)
  triggers: list[dict[str, Any]] = []
  for year, bucket in sorted(interest_by_year.items(), reverse=True):
    amount = round_ore(bucket["amount"])
    if amount >= 100:
      triggers.append(
        {
          "kind": "owner_loan_interest",
          "year": year,
          "amount": amount,
          "interest_accounts": sorted(bucket["interest"]),
          "loan_accounts": sorted(bucket["loans"]),
        }
      )
  dividend = round_ore(dividend_debit if dividend_debit > 0 else dividend_credit)
  if dividend > 0:
    triggers.append({"kind": "dividend", "account_number": "2898", "amount": dividend})
  return triggers


@dataclass
class EntryLines:
  calls: list[dict[str, Any]] = field(default_factory=list)
  lines: list[dict[str, Any]] = field(default_factory=list)


@pytest.fixture
def entry_lines(monkeypatch: pytest.MonkeyPatch) -> EntryLines:
  """fetchEntryLines as the TS mocked it; the ku-signal rule faked only while it is tax's stub."""
  fake = EntryLines()

  async def fetch(_session: AsyncSession, **kwargs: Any) -> list[dict[str, Any]]:
    fake.calls.append(kwargs)
    return fake.lines

  monkeypatch.setattr(settings_endpoints, "fetch_entry_lines", fetch)
  fake_while_stubbed(monkeypatch, settings_endpoints.tax, "is_owner_loan_interest_account", is_owner_loan_interest_account, "8410")
  fake_while_stubbed(monkeypatch, settings_endpoints.tax, "ku_signal_triggers", ku_signal_triggers, [])
  return fake


def line(entry_id: str, account: str, debit: float | str | None, credit: float | str | None, entry_date: str = "2026-06-30") -> dict[str, Any]:
  """A row as fetch_entry_lines returns it: the numeric money columns as Decimal (None stays a SQL null)."""
  return {
    "journal_entry_id": entry_id,
    "account_number": account,
    "debit_amount": None if debit is None else Decimal(str(debit)),
    "credit_amount": None if credit is None else Decimal(str(credit)),
    "journal_entries": {"entry_date": entry_date},
  }


class RecordingQuery:
  def __init__(self) -> None:
    self.calls: list[tuple[str, tuple[Any, ...]]] = []

  def __getattr__(self, name: str) -> Any:
    def record(*args: Any, **_kwargs: Any) -> "RecordingQuery":
      self.calls.append((name, args))
      return self

    return record


class TestKuSignal:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/settings/ku-signal")).status_code == 401

  async def test_reports_a_ku_signal_for_an_ekonomisk_forening_with_vinstutdelning_postings(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, entry_lines: EntryLines
  ) -> None:
    await set_settings_form(session, company, user, "ekonomisk_forening")
    entry_lines.lines = [line("je-1", "2898", 0, 50000)]
    response = await client.get("/settings/ku-signal")
    assert response.json() == {"data": {"has_ku_signal": True, "triggers": [{"kind": "dividend", "account_number": "2898", "amount": 50000}]}}

  async def test_names_the_interest_and_the_loan_account_when_an_agarlan_carries_interest(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, entry_lines: EntryLines
  ) -> None:
    await set_settings_form(session, company, user, "aktiebolag")
    entry_lines.lines = [line("je-1", "8410", 1250.5, 0), line("je-1", "2393", 0, 1250.5)]
    response = await client.get("/settings/ku-signal")
    assert response.status_code == 200
    assert response.json()["data"]["triggers"] == [
      {"kind": "owner_loan_interest", "year": 2026, "amount": 1250.5, "interest_accounts": ["8410"], "loan_accounts": ["2393"]}
    ]
    # Posted, non-storno verifikat of this company from the previous calendar year on.
    query = RecordingQuery()
    entry_lines.calls[0]["filter_entries"](query)
    assert ("eq", ("company_id", company)) in query.calls
    assert ("eq", ("status", "posted")) in query.calls
    assert ("neq", ("source_type", "storno")) in query.calls

  async def test_reports_no_signal_for_an_interest_free_agarlan(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, entry_lines: EntryLines
  ) -> None:
    # crm#1171: a loan on 2393/2893 without interest used to fire for every interest-free ägarlån.
    await set_settings_form(session, company, user, "aktiebolag")
    entry_lines.lines = [line("je-1", "2393", 0, 4000)]
    response = await client.get("/settings/ku-signal")
    assert response.status_code == 200
    assert response.json() == {"data": {"has_ku_signal": False, "triggers": []}}

  async def test_leaves_the_bokslutsverifikat_out(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, entry_lines: EntryLines
  ) -> None:
    await set_settings_form(session, company, user, "aktiebolag")
    period_id = await insert_fiscal_period(session, user.id, company, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
    seeded = Seeded(user_id=user.id, company_id=company, fiscal_period_id=period_id)
    closing_id = await insert_posted_journal_entry(session, seeded, voucher_number=1, entry_date=date(2025, 12, 31))
    await session.execute(text("UPDATE fiscal_periods SET closing_entry_id = :e WHERE id = :p"), {"e": closing_id, "p": period_id})
    entry_lines.lines = [line(str(closing_id), "8410", 0, 900), line(str(closing_id), "2393", 900, 0)]
    response = await client.get("/settings/ku-signal")
    assert response.json() == {"data": {"has_ku_signal": False, "triggers": []}}

  async def test_never_signals_for_enskild_firma_even_with_matching_postings(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, entry_lines: EntryLines
  ) -> None:
    await set_settings_form(session, company, user, "enskild_firma")
    entry_lines.lines = [line("je-1", "8410", 500, 0), line("je-1", "2893", 0, 500)]
    response = await client.get("/settings/ku-signal")
    assert response.status_code == 200
    assert response.json() == {"data": {"has_ku_signal": False, "triggers": []}}
    assert entry_lines.calls == []

  async def test_hands_the_rule_decimal_amounts_with_null_as_zero(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, entry_lines: EntryLines, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Money stays Decimal (CLAUDE.md hard rule 6): 0.1 + 0.2 must not drift on the way to the 100 kr floor.
    await set_settings_form(session, company, user, "aktiebolag")
    seen: list[dict[str, Any]] = []

    def spy(lines: list[dict[str, Any]], excluded: Any = frozenset()) -> list[dict[str, Any]]:
      seen.extend(lines)
      return ku_signal_triggers(lines, excluded)

    monkeypatch.setattr(settings_endpoints.tax, "ku_signal_triggers", spy)
    entry_lines.lines = [line("je-1", "8410", "99.9", None), line("je-1", "8410", "0.1", "NaN"), line("je-1", "2393", None, "100")]
    response = await client.get("/settings/ku-signal")
    assert [(type(x["debit_amount"]), type(x["credit_amount"])) for x in seen] == [(Decimal, Decimal)] * 3
    assert [(x["debit_amount"], x["credit_amount"]) for x in seen] == [
      (Decimal("99.9"), Decimal(0)),
      (Decimal("0.1"), Decimal(0)),
      (Decimal(0), Decimal("100")),
    ]
    assert response.json()["data"]["triggers"] == [
      {"kind": "owner_loan_interest", "year": 2026, "amount": 100, "interest_accounts": ["8410"], "loan_accounts": ["2393"]}
    ]


# ── /settings/invoice-font ───────────────────────────────────────────────────────────────────────────────────


def detect_font(content: bytes) -> str | None:
  """font-files.ts detectInvoiceFontFileFormat (invoicing's stub): 00 01 00 00 or 'true' is TTF, 'wOFF' is WOFF."""
  if len(content) < 4:
    return None
  if content[:4] == b"\x00\x01\x00\x00" or content[:4] == b"true":
    return "ttf"
  return "woff" if content[:4] == b"wOFF" else None


@pytest.fixture
def font_files(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_while_stubbed(monkeypatch, settings_endpoints.invoices, "detect_invoice_font_file_format", detect_font, b"")
  fake_while_stubbed(monkeypatch, settings_endpoints.invoices, "get_invoice_font_content_type", lambda f: "font/ttf" if f == "ttf" else "font/woff", "ttf")


def stored(bucket: str, company_id: UUID) -> list[str]:
  folder = Path(settings.FILES_DIR) / bucket / str(company_id)
  return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []


def font_upload(size: int = 8, signature: bytes = b"\x00\x01\x00\x00", name: str = "brand.ttf") -> dict[str, Any]:
  content = bytearray(size)
  content[: min(len(signature), size)] = signature[:size]
  return {"files": {"file": (name, bytes(content), "font/ttf")}}


async def with_settings(session: AsyncSession, company_id: UUID, user: User) -> None:
  await session.execute(text("INSERT INTO company_settings (company_id, user_id) VALUES (:c, :u)"), {"c": company_id, "u": user.id})


async def member_company(session: AsyncSession, user: User) -> UUID:
  company_id = await make_company(session, user, role="member")
  await with_settings(session, company_id, user)
  return company_id


async def font_row(session: AsyncSession, company_id: UUID) -> tuple[Any, ...]:
  sql = "SELECT invoice_font_family, invoice_custom_font_path, invoice_custom_font_name FROM company_settings WHERE company_id = :c"
  return tuple((await session.execute(text(sql), {"c": company_id})).one())


async def set_logo_url(session: AsyncSession, company_id: UUID, url: str) -> None:
  await session.execute(text("UPDATE company_settings SET logo_url = :u WHERE company_id = :c"), {"u": url, "c": company_id})


@pytest.mark.usefixtures("font_files")
class TestInvoiceFont:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", "/settings/invoice-font", **font_upload())).status_code == 401

  async def test_refuses_a_member_with_403_before_anything_reaches_the_bucket_or_the_row(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    company_id = await member_company(session, user)
    response = await client.post("/settings/invoice-font", **font_upload())
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"
    assert response.json()["error"]["details"]["required_roles"] == ["owner", "admin"]
    assert stored("invoice-fonts", company_id) == []

  async def test_returns_400_for_a_file_with_an_invalid_font_signature(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.post("/settings/invoice-font", **font_upload(signature=b"%PDF"))
    assert response.status_code == 400
    assert response.json() == {"error": "Filen är inte ett giltigt TTF- eller WOFF-typsnitt."}

  async def test_returns_400_when_the_font_exceeds_5_mb(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.post("/settings/invoice-font", **font_upload(size=5 * 1024 * 1024 + 1))
    assert response.status_code == 400
    assert "5 MB" in response.json()["error"]

  async def test_returns_404_and_takes_the_upload_back_when_no_settings_row_was_written(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.post("/settings/invoice-font", **font_upload())
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"
    assert response.json()["error"]["message"] == "Inställningarna hittades inte."
    assert stored("invoice-fonts", company) == []

  async def test_uploads_a_valid_ttf_and_selects_it_for_invoice_pdfs(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await with_settings(session, company, user)
    response = await client.post("/settings/invoice-font", **font_upload())
    assert response.status_code == 200
    data = response.json()["data"]
    assert (data["invoice_font_family"], data["invoice_custom_font_name"]) == ("Custom", "brand.ttf")
    [name] = stored("invoice-fonts", company)
    assert data["invoice_custom_font_path"] == f"{company}/{name}"
    assert name.startswith("invoice-font-") and name.endswith(".ttf")
    row = (
      await session.execute(text("SELECT invoice_font_family, invoice_custom_font_path FROM company_settings WHERE company_id = :c"), {"c": company})
    ).one()
    assert tuple(row) == ("Custom", f"{company}/{name}")

  async def test_uploads_a_valid_woff_with_its_normalized_content_type(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await with_settings(session, company, user)
    uploads: list[tuple[str, str, str]] = []
    real_upload = settings_endpoints.public_files.upload

    async def recording(bucket: str, path: str, content: bytes, content_type: str) -> None:
      uploads.append((bucket, path, content_type))
      await real_upload(bucket, path, content, content_type)

    monkeypatch.setattr(settings_endpoints.public_files, "upload", recording)
    response = await client.post("/settings/invoice-font", **font_upload(signature=b"wOFF", name="brand.woff"))
    assert response.status_code == 200
    [(bucket, path, content_type)] = uploads
    assert bucket == "invoice-fonts"
    assert path.startswith(f"{company}/invoice-font-") and path.endswith(".woff")
    assert content_type == "font/woff"

  async def test_delete_removes_the_custom_font_and_restores_helvetica(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await with_settings(session, company, user)
    assert (await client.post("/settings/invoice-font", **font_upload())).status_code == 200
    response = await client.delete("/settings/invoice-font")
    assert response.status_code == 200
    assert response.json() == {"data": {"invoice_font_family": "Helvetica", "invoice_custom_font_path": None, "invoice_custom_font_name": None}}
    assert stored("invoice-fonts", company) == []

  async def test_delete_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "DELETE", "/settings/invoice-font")).status_code == 401

  async def test_delete_refuses_a_member_and_leaves_the_font_in_place(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await member_company(session, user)
    path = f"{company_id}/invoice-font-1.ttf"
    await settings_endpoints.public_files.upload("invoice-fonts", path, b"\x00\x01\x00\x00", "font/ttf")
    assert (await client.delete("/settings/invoice-font")).status_code == 403
    assert stored("invoice-fonts", company_id) == ["invoice-font-1.ttf"]

  async def test_delete_keeps_the_file_when_no_settings_row_was_written(self, client: httpx.AsyncClient, company: UUID) -> None:
    await settings_endpoints.public_files.upload("invoice-fonts", f"{company}/invoice-font-1.ttf", b"\x00\x01\x00\x00", "font/ttf")
    response = await client.delete("/settings/invoice-font")
    assert response.status_code == 404
    assert stored("invoice-fonts", company) == ["invoice-font-1.ttf"]


# ── /settings/logo ───────────────────────────────────────────────────────────────────────────────────────────

PNG_MAGIC = bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A])
JPEG_MAGIC = bytes([0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, 0x4A, 0x46, 0x49, 0x46])
WEBP_MAGIC = bytes([0x52, 0x49, 0x46, 0x46, 0x00, 0x00, 0x00, 0x00, 0x57, 0x45, 0x42, 0x50])
SVG_SOURCE = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(document.cookie)</script></svg>'


def detect_magic(content: bytes) -> str | None:
  """document-service.ts detectFileMagic for the formats these cases send (bookkeeping's stub)."""
  if len(content) < 4:
    return None
  if content[:4] == PNG_MAGIC[:4]:
    return "image/png"
  if content[:3] == b"\xff\xd8\xff":
    return "image/jpeg"
  if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
    return "image/webp"
  return "application/pdf" if b"%PDF-" in content[:1029] else None


def with_magic(magic: bytes, size: int = 64) -> bytes:
  return magic + bytes(max(size, len(magic)) - len(magic))


def logo_upload(content: bytes, content_type: str = "image/png", name: str = "logo.png") -> dict[str, Any]:
  return {"files": {"file": (name, content, content_type)}}


@pytest.fixture
def file_magic(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_while_stubbed(monkeypatch, settings_endpoints.bookkeeping, "detect_file_magic", detect_magic, b"")


async def logo_url(session: AsyncSession, company_id: UUID) -> str | None:
  return (await session.execute(text("SELECT logo_url FROM company_settings WHERE company_id = :c"), {"c": company_id})).scalar_one_or_none()


@pytest.mark.usefixtures("file_magic")
class TestLogo:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", "/settings/logo", **logo_upload(with_magic(PNG_MAGIC)))).status_code == 401

  async def test_refuses_a_member_with_403_and_leaves_the_logo_the_company_has(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await member_company(session, user)
    await settings_endpoints.public_files.upload("logos", f"{company_id}/logo-old.png", with_magic(PNG_MAGIC), "image/png")
    response = await client.post("/settings/logo", **logo_upload(with_magic(PNG_MAGIC)))
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"
    assert response.json()["error"]["details"]["required_roles"] == ["owner", "admin"]
    assert stored("logos", company_id) == ["logo-old.png"]

  async def test_keeps_the_old_logo_and_takes_the_upload_back_when_no_settings_row_was_written(self, client: httpx.AsyncClient, company: UUID) -> None:
    await settings_endpoints.public_files.upload("logos", f"{company}/logo-old.png", with_magic(PNG_MAGIC), "image/png")
    response = await client.post("/settings/logo", **logo_upload(with_magic(PNG_MAGIC)))
    assert response.status_code == 404
    assert stored("logos", company) == ["logo-old.png"]

  async def test_removes_the_old_logo_only_after_the_row_points_at_the_new_one(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await with_settings(session, company, user)
    await settings_endpoints.public_files.upload("logos", f"{company}/logo-old.png", with_magic(PNG_MAGIC), "image/png")
    response = await client.post("/settings/logo", **logo_upload(with_magic(PNG_MAGIC)))
    assert response.status_code == 200
    [name] = stored("logos", company)
    assert name != "logo-old.png"
    assert (await logo_url(session, company) or "").endswith(name)

  async def test_returns_400_when_no_file_is_attached(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.post("/settings/logo", data={"other": "x"}, files={"unrelated": ("x.txt", b"x", "text/plain")})
    assert response.status_code == 400
    assert response.json() == {"error": "Ingen fil angiven"}

  async def test_returns_400_for_an_unsupported_file_type(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.post("/settings/logo", **logo_upload(bytes(3), "application/pdf", "logo.pdf"))
    assert response.status_code == 400
    assert stored("logos", company) == []

  async def test_refuses_svg_even_when_declared_as_image_svg_xml(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.post("/settings/logo", **logo_upload(SVG_SOURCE, "image/svg+xml", "logo.svg"))
    assert response.status_code == 400
    assert response.json() == {"error": "Otillåten filtyp. Tillåtna: PNG, JPG, WebP."}
    assert stored("logos", company) == []

  async def test_refuses_svg_bytes_smuggled_under_a_declared_image_png_type(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.post("/settings/logo", **logo_upload(SVG_SOURCE))
    assert response.status_code == 400
    assert "PNG, JPG, WebP" in response.json()["error"]
    assert stored("logos", company) == []

  async def test_refuses_an_html_document_declared_as_an_image(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.post("/settings/logo", **logo_upload(b"<!doctype html><script>alert(1)</script>", "image/jpeg", "logo.jpg"))
    assert response.status_code == 400
    assert stored("logos", company) == []

  async def test_refuses_a_pdf_declared_as_an_image(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.post("/settings/logo", **logo_upload(b"%PDF-1.4\n%%EOF"))
    assert response.status_code == 400
    assert stored("logos", company) == []

  async def test_returns_400_when_the_logo_exceeds_10_mb(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.post("/settings/logo", **logo_upload(with_magic(PNG_MAGIC, 10 * 1024 * 1024 + 1)))
    assert response.status_code == 400
    assert "10 MB" in response.json()["error"]

  async def test_accepts_a_logo_larger_than_the_previous_2_mb_limit(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await with_settings(session, company, user)
    assert (await client.post("/settings/logo", **logo_upload(with_magic(PNG_MAGIC, 2 * 1024 * 1024 + 1)))).status_code == 200

  async def test_uploads_a_png_under_its_sniffed_type_and_returns_the_public_url(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await with_settings(session, company, user)
    monkeypatch.setattr(settings, "API_BASE_URL", "https://api.fortknox.test")
    response = await client.post("/settings/logo", **logo_upload(with_magic(PNG_MAGIC)))
    assert response.status_code == 200
    [name] = stored("logos", company)
    assert name.startswith("logo-") and name.endswith(".png")
    url = f"https://api.fortknox.test/storage/v1/object/public/logos/{company}/{name}"
    assert response.json() == {"data": {"logo_url": url}}
    assert await logo_url(session, company) == url

  async def test_stores_the_type_the_bytes_prove_not_the_declared_one(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await with_settings(session, company, user)
    response = await client.post("/settings/logo", **logo_upload(with_magic(JPEG_MAGIC), "image/png", "logo.png"))
    assert response.status_code == 200
    [name] = stored("logos", company)
    assert name.endswith(".jpg")

  async def test_accepts_webp_by_magic_bytes(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await with_settings(session, company, user)
    response = await client.post("/settings/logo", **logo_upload(with_magic(WEBP_MAGIC), "image/webp", "logo.webp"))
    assert response.status_code == 200
    [name] = stored("logos", company)
    assert name.endswith(".webp")


class TestDeleteLogo:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "DELETE", "/settings/logo")).status_code == 401

  async def test_refuses_a_member_with_403_and_removes_nothing(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await member_company(session, user)
    await settings_endpoints.public_files.upload("logos", f"{company_id}/logo-old.png", with_magic(PNG_MAGIC), "image/png")
    assert (await client.delete("/settings/logo")).status_code == 403
    assert stored("logos", company_id) == ["logo-old.png"]

  async def test_keeps_the_file_when_no_settings_row_was_written_so_logo_url_never_points_at_nothing(self, client: httpx.AsyncClient, company: UUID) -> None:
    await settings_endpoints.public_files.upload("logos", f"{company}/logo-old.png", with_magic(PNG_MAGIC), "image/png")
    assert (await client.delete("/settings/logo")).status_code == 404
    assert stored("logos", company) == ["logo-old.png"]

  async def test_clears_logo_url_then_removes_the_files(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await with_settings(session, company, user)
    await set_logo_url(session, company, "https://old.example/logo.png")
    await settings_endpoints.public_files.upload("logos", f"{company}/logo-old.png", with_magic(PNG_MAGIC), "image/png")
    response = await client.delete("/settings/logo")
    assert response.status_code == 200
    assert response.json() == {"data": {"logo_url": None}}
    assert await logo_url(session, company) is None
    assert stored("logos", company) == []


# ── company_settings is owner/admin only ───────────────────────────────────────────────────────────────────
# At the pin the routes themselves are owner/admin (requireAdmin) and write through writeCompanySettings, which asks
# the role again: a member is refused before any file or row is touched.


@pytest.mark.usefixtures("font_files", "file_magic")
class TestCompanySettingsAdminOnly:
  async def test_invoice_font_upload_by_a_member_is_refused_and_writes_nothing(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await member_company(session, user)
    before = await font_row(session, company_id)
    assert (await client.post("/settings/invoice-font", **font_upload())).status_code == 403
    assert stored("invoice-fonts", company_id) == []
    assert await font_row(session, company_id) == before

  async def test_invoice_font_upload_by_an_admin_is_written(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user, role="admin")
    await with_settings(session, company_id, user)
    assert (await client.post("/settings/invoice-font", **font_upload())).status_code == 200
    assert (await font_row(session, company_id))[0] == "Custom"

  async def test_logo_upload_by_a_member_is_refused_without_writing_the_url(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await member_company(session, user)
    await set_logo_url(session, company_id, "https://old.example/logo.png")
    assert (await client.post("/settings/logo", **logo_upload(with_magic(PNG_MAGIC)))).status_code == 403
    assert await logo_url(session, company_id) == "https://old.example/logo.png"
