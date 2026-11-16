"""Accounted's src/app/api/settings/__tests__/route.test.ts (PUT /api/settings), against PUT /settings.

The route and lib/company/settings-service.ts are tenancy's (tenancy.api.02, api.companies.settings_service); the test
file was filed with auth's chunk. They run over the real app and database:
the TS's queued company_settings answers become a seeded company_settings row, the role mocks real
company_members rows, "the deadlines count" real system deadlines rows, and the open vacation balances real
employee_vacation_balances rows. regenerateTaxDeadlinesForUser (tax's write) stays a recorder, as the TS mocked only
that function: the settings service calls it as `api.deadlines.service.regenerate_tax_deadlines_for_user`, the seam
these tests replace, and the open-balances count as `api.companies.settings_service.count_open_vacation_balances`.
Every save reaches tax's deadline helpers (has_tax_relevant_fields, should_regenerate_tax_deadlines,
to_deadline_settings: PortStubs until tax lands), so the module stays needs_stub on them (RULINGS 14).
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.companies import settings_service
from api.deadlines import service as tax_deadlines
from api.models.user import User
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# The cases whose request gets past the refusals to the save: it reaches tax's deadline helpers (RULINGS 14).
needs_tax = pytest.mark.needs_stub("api.deadlines.service.has_tax_relevant_fields")


class Regenerations:
  def __init__(self) -> None:
    self.calls: list[tuple[Any, ...]] = []

  async def __call__(self, *args: Any, **kwargs: Any) -> None:
    self.calls.append(args)


@pytest.fixture
def regenerate(monkeypatch: pytest.MonkeyPatch) -> Regenerations:
  recorder = Regenerations()
  monkeypatch.setattr(tax_deadlines, "regenerate_tax_deadlines_for_user", recorder)
  return recorder


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  """The active company: the test user is its owner (admin for the route's gate)."""
  company_id = uuid4()
  await session.execute(
    text("INSERT INTO companies (id, name, entity_type, created_by) VALUES (:c, 'Test AB', 'aktiebolag', :u)"),
    {"c": company_id, "u": user.id},
  )
  await session.execute(text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, 'owner')"), {"c": company_id, "u": user.id})
  await session.execute(
    text("INSERT INTO user_preferences (user_id, active_company_id) VALUES (:u, :c) ON CONFLICT (user_id) DO UPDATE SET active_company_id = :c"),
    {"u": user.id, "c": company_id},
  )
  return company_id


async def stored(session: AsyncSession, company_id: UUID, **columns: Any) -> None:
  """The company_settings row the TS's first queued answer stood for."""
  values = {"onboarding_complete": True, **columns}
  names = ", ".join(values)
  params = ", ".join(f":{k}" for k in values)
  updates = ", ".join(f"{k} = EXCLUDED.{k}" for k in values)
  await session.execute(
    text(f"INSERT INTO company_settings (company_id, {names}) VALUES (:company_id, {params}) ON CONFLICT (company_id) DO UPDATE SET {updates}"),
    {"company_id": company_id, **values},
  )


async def system_deadlines(session: AsyncSession, user: User, company_id: UUID, count: int) -> None:
  for i in range(count):
    await session.execute(
      text("""
        INSERT INTO deadlines (user_id, company_id, title, due_date, deadline_type, is_auto_generated, source, tax_deadline_type)
        VALUES (:u, :c, :t, :d, 'tax', true, 'system', 'moms_monthly')
      """),
      {"u": user.id, "c": company_id, "t": f"Moms {i}", "d": date(2026, 1 + i % 12, 12)},
    )


async def open_vacation_balances(session: AsyncSession, user: User, company_id: UUID, count: int) -> None:
  for i in range(count):
    employee_id = (
      await session.execute(
        text("""
          INSERT INTO employees (company_id, user_id, first_name, last_name, personnummer, personnummer_last4, employment_start)
          VALUES (:c, :u, 'Anna', :ln, :pnr, :last4, '2026-01-01') RETURNING id
        """),
        {"c": company_id, "u": user.id, "ln": f"Andersson {i}", "pnr": f"19800101-{1234 + i}", "last4": str(1234 + i)},
      )
    ).scalar_one()
    await session.execute(
      text("INSERT INTO employee_vacation_balances (company_id, employee_id, vacation_year_start, status) VALUES (:c, :e, '2026-01-01', 'open')"),
      {"c": company_id, "e": employee_id},
    )


async def as_role(session: AsyncSession, user: User, company_id: UUID, role: str) -> None:
  await session.execute(text("UPDATE company_members SET role = :r WHERE company_id = :c AND user_id = :u"), {"r": role, "c": company_id, "u": user.id})


async def column(session: AsyncSession, company_id: UUID, name: str) -> Any:
  return (await session.execute(text(f"SELECT {name} FROM company_settings WHERE company_id = :c"), {"c": company_id})).scalar_one_or_none()


async def put(client: httpx.AsyncClient, body: dict[str, Any]) -> httpx.Response:
  return await client.put("/settings", json=body)


class TestPutSettings:
  async def test_returns_401_when_not_authenticated(self, app: Any, client: httpx.AsyncClient, company: UUID) -> None:
    from api.common.route_context import request_user

    previous = app.dependency_overrides[request_user]
    app.dependency_overrides[request_user] = lambda: None
    try:
      assert (await put(client, {"company_name": "New Name"})).status_code == 401
    finally:
      app.dependency_overrides[request_user] = previous

  async def test_returns_403_for_anyone_who_is_not_owner_or_admin_before_touching_the_table(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, company_name="Old Name")
    await as_role(session, user, company, "member")
    assert (await put(client, {"company_name": "New Name"})).status_code == 403
    assert await column(session, company, "company_name") == "Old Name"

  @needs_tax
  async def test_updates_the_settings_on_the_happy_path(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, regenerate: Regenerations
  ) -> None:
    await stored(session, company, entity_type="enskild_firma", onboarding_complete=False)
    await system_deadlines(session, user, company, 5)
    res = await put(client, {"company_name": "New Name"})
    assert res.status_code == 200
    assert res.json()["data"]["company_name"] == "New Name"
    assert regenerate.calls == []

  @needs_tax
  async def test_stores_voucher_series_labels_with_trimmed_names_and_cleared_letters_stripped(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag")
    await system_deadlines(session, user, company, 5)
    res = await put(client, {"voucher_series_labels": {"L": " Lön ", "K": "", "M": "   "}})
    assert res.status_code == 200
    assert res.json()["data"]["voucher_series_labels"] == {"L": "Lön"}
    assert await column(session, company, "voucher_series_labels") == {"L": "Lön"}

  @needs_tax
  async def test_stores_the_standard_voucher_series_set_as_sent(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    from api.bookkeeping.voucher_series_resolver import STANDARD_VOUCHER_SERIES_MAP as standard  # type: ignore[import-not-found]

    await stored(session, company, entity_type="aktiebolag")
    await system_deadlines(session, user, company, 5)
    res = await put(client, {"default_voucher_series_per_source_type": dict(standard)})
    assert res.status_code == 200
    assert res.json()["data"]["default_voucher_series_per_source_type"] == dict(standard)
    assert await column(session, company, "default_voucher_series_per_source_type") == dict(standard)

  async def test_rejects_a_voucher_series_labels_key_that_is_not_a_single_uppercase_letter(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await put(client, {"voucher_series_labels": {"lön": "Lön"}})).status_code == 400

  @needs_tax
  async def test_accepts_the_mileage_enabled_visibility_toggle(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, regenerate: Regenerations
  ) -> None:
    await stored(session, company, entity_type="enskild_firma")
    await system_deadlines(session, user, company, 5)
    res = await put(client, {"mileage_enabled": True})
    assert res.status_code == 200
    assert res.json()["data"]["mileage_enabled"] is True
    assert regenerate.calls == []

  @needs_tax
  async def test_turning_dimensions_on_registers_the_codes_already_on_journal_lines_in_the_save_itself(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    from api.tests.fixtures.pg import insert_fiscal_period  # the tagged line needs a posted entry in a period

    await stored(session, company, entity_type="aktiebolag", dimensions_enabled=False)
    await system_deadlines(session, user, company, 5)
    period = await insert_fiscal_period(session, user.id, company)
    entry = (
      await session.execute(
        text("""
          INSERT INTO journal_entries (user_id, company_id, fiscal_period_id, entry_date, description, status, source_type)
          VALUES (:u, :c, :p, '2026-03-01', 'Projekt', 'draft', 'manual') RETURNING id
        """),
        {"u": user.id, "c": company, "p": period},
      )
    ).scalar_one()
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, dimensions)
        VALUES (:e, '1930', 100, 0, '{"6": "P001"}'), (:e, '3001', 0, 100, '{}')
      """),
      {"e": entry},
    )
    res = await put(client, {"dimensions_enabled": True})
    assert res.status_code == 200
    assert res.json()["dimension_codes_imported"] == 1
    row = (
      await session.execute(
        text("""
          SELECT v.code, v.name, v.is_active FROM dimension_values v JOIN dimensions d ON d.id = v.dimension_id
           WHERE v.company_id = :c AND d.sie_dim_no = 6
        """),
        {"c": company},
      )
    ).one()
    assert (row.code, row.name, row.is_active) == ("P001", "P001", False)

  @needs_tax
  async def test_does_not_scan_again_when_the_save_leaves_dimensions_on(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag", dimensions_enabled=True)
    await system_deadlines(session, user, company, 5)
    res = await put(client, {"dimensions_enabled": True})
    assert res.status_code == 200
    assert res.json()["dimension_codes_imported"] is None

  @needs_tax
  async def test_accepts_the_invoice_type_visibility_toggles(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, regenerate: Regenerations
  ) -> None:
    await stored(session, company, entity_type="enskild_firma")
    await system_deadlines(session, user, company, 5)
    res = await put(client, {"quotes_enabled": False, "recurring_invoices_enabled": False})
    assert res.status_code == 200
    assert (res.json()["data"]["quotes_enabled"], res.json()["data"]["recurring_invoices_enabled"]) == (False, False)
    assert regenerate.calls == []

  async def test_rejects_a_non_boolean_invoice_type_toggle_value(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await stored(session, company, entity_type="enskild_firma")
    assert (await put(client, {"proforma_enabled": "nej"})).status_code == 400

  @needs_tax
  async def test_round_trips_share_capital_fields_and_clears_them_with_null(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag")
    await system_deadlines(session, user, company, 5)
    res = await put(client, {"aktiekapital": 25000, "antal_aktier": 500})
    assert res.status_code == 200
    assert (res.json()["data"]["aktiekapital"], res.json()["data"]["antal_aktier"]) == (25000, 500)
    cleared = await put(client, {"aktiekapital": None, "antal_aktier": None})
    assert cleared.status_code == 200
    assert (cleared.json()["data"]["aktiekapital"], cleared.json()["data"]["antal_aktier"]) == (None, None)

  async def test_rejects_non_positive_aktiekapital_and_fractional_antal_aktier(self, client: httpx.AsyncClient, company: UUID) -> None:
    for body in ({"aktiekapital": 0}, {"aktiekapital": -25000}, {"aktiekapital": 25000.5}, {"antal_aktier": 0}, {"antal_aktier": 500.5}):
      assert (await put(client, body)).status_code == 400, body

  async def test_rejects_aktiekapital_without_antal_aktier_with_a_clear_message(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await stored(session, company, entity_type="aktiebolag", aktiekapital=None, antal_aktier=None)
    res = await put(client, {"aktiekapital": 25000, "antal_aktier": None})
    assert res.status_code == 400
    assert "antal aktier" in res.json()["error"]
    assert await column(session, company, "aktiekapital") is None

  async def test_rejects_clearing_only_one_half_of_a_stored_share_capital_pair(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await stored(session, company, entity_type="aktiebolag", aktiekapital=25000, antal_aktier=500)
    res = await put(client, {"antal_aktier": None})
    assert res.status_code == 400
    assert "antal aktier" in res.json()["error"]
    assert await column(session, company, "antal_aktier") == 500

  @needs_tax
  async def test_allows_updating_one_half_when_the_other_half_is_already_stored(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag", aktiekapital=25000, antal_aktier=500)
    await system_deadlines(session, user, company, 5)
    assert (await put(client, {"aktiekapital": 50000})).status_code == 200

  @needs_tax
  async def test_updates_invoice_email_recipients_and_payment_accounts(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    updates = {
      "invoice_email_cc_addresses": ["info@example.com", "owner@example.com"],
      "invoice_email_bcc_addresses": ["archive@example.com"],
      "invoice_payment_accounts": {"EUR": {"bank_name": "Example Bank", "iban": "SE0022222222222222222222", "bic": "EXAMSESS"}},
    }
    await stored(session, company, entity_type="aktiebolag")
    await as_role(session, user, company, "admin")
    await system_deadlines(session, user, company, 5)
    res = await put(client, updates)
    assert res.status_code == 200
    for key, value in updates.items():
      assert res.json()["data"][key] == value

  async def test_rejects_fixed_invoice_recipient_changes_from_a_regular_member(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag")
    await as_role(session, user, company, "member")
    res = await put(client, {"invoice_email_bcc_addresses": ["archive@example.com"]})
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "FORBIDDEN"
    assert res.json()["error"]["details"]["required_roles"] == ["owner", "admin"]

  async def test_rejects_a_reply_address_change_from_a_regular_member(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag")
    await as_role(session, user, company, "member")
    res = await put(client, {"invoice_email_reply_to": "svar@example.com"})
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "FORBIDDEN"

  @needs_tax
  async def test_saves_and_clears_the_reply_address_for_an_admin(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await stored(session, company, entity_type="aktiebolag")
    await as_role(session, user, company, "admin")
    await system_deadlines(session, user, company, 5)
    saved = await put(client, {"invoice_email_reply_to": " svar@example.com "})
    assert saved.json()["data"]["invoice_email_reply_to"] == "svar@example.com"
    assert (await put(client, {"invoice_email_reply_to": None})).status_code == 200

  async def test_rejects_a_malformed_reply_address(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await stored(session, company, entity_type="aktiebolag")
    assert (await put(client, {"invoice_email_reply_to": "svara till mig"})).status_code == 400

  async def test_rejects_invoice_payment_instruction_changes_from_a_regular_member(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag")
    await as_role(session, user, company, "member")
    res = await put(client, {"invoice_payment_accounts": {"SEK": {"bankgiro": "123-4567"}}, "bankgiro": "123-4567"})
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "FORBIDDEN"
    assert res.json()["error"]["details"]["required_roles"] == ["owner", "admin"]

  async def test_rejects_invalid_invoice_recipients_with_otherwise_valid_payment_accounts(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag")
    res = await put(
      client,
      {"invoice_email_cc_addresses": ["not-an-email"], "invoice_payment_accounts": {"EUR": {"bank_name": "Example Bank", "iban": "SE0022222222222222222222"}}},
    )
    assert res.status_code == 400

  async def test_rejects_a_foreign_payment_account_without_iban_with_valid_recipients(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag")
    res = await put(client, {"invoice_email_cc_addresses": ["billing@example.com"], "invoice_payment_accounts": {"EUR": {"bank_name": "Example Bank"}}})
    assert res.status_code == 400

  @needs_tax
  async def test_regenerates_deadlines_when_unchanged_tax_settings_are_saved(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, regenerate: Regenerations
  ) -> None:
    await stored(
      session, company, entity_type="aktiebolag", moms_period="monthly", f_skatt=True, vat_registered=False, pays_salaries=False, fiscal_year_start_month=1
    )
    assert (await put(client, {"f_skatt": True, "vat_registered": False})).status_code == 200
    [call] = regenerate.calls
    assert str(company) in [str(a) for a in call]
    settings_arg = next(a for a in call if isinstance(a, dict))
    assert (settings_arg["entity_type"], settings_arg["f_skatt"]) == ("aktiebolag", True)

  @needs_tax
  async def test_updates_all_three_reminder_thresholds(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await stored(session, company, entity_type="aktiebolag", reminder_days_level_1=15, reminder_days_level_2=30, reminder_days_level_3=45)
    await system_deadlines(session, user, company, 5)
    res = await put(client, {"reminder_days_level_1": 7, "reminder_days_level_2": 21, "reminder_days_level_3": 35})
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["reminder_days_level_1"], data["reminder_days_level_2"], data["reminder_days_level_3"]) == (7, 21, 35)

  @needs_tax
  async def test_regenerates_tax_deadlines_when_the_company_has_none_yet(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, regenerate: Regenerations
  ) -> None:
    await stored(
      session, company, entity_type="aktiebolag", moms_period="quarterly", f_skatt=True, vat_registered=True, pays_salaries=True, fiscal_year_start_month=1
    )
    # A save with NO tax-relevant field: only the zero-count self-heal path can trigger regeneration.
    assert (await put(client, {"company_name": "Self Heal AB"})).status_code == 200
    assert len(regenerate.calls) == 1

  @needs_tax
  async def test_clears_vat_dependent_flags_when_vat_registration_is_turned_off(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, regenerate: Regenerations
  ) -> None:
    await stored(
      session,
      company,
      entity_type="aktiebolag",
      vat_registered=True,
      vat_number="SE556012579001",
      moms_period="quarterly",
      vat_taxable_base_over_40m=False,
      vat_has_eu_trade=True,
      periodisk_sammanstallning_enabled=True,
    )
    assert (await put(client, {"vat_registered": False})).status_code == 200
    assert len(regenerate.calls) == 1
    assert (await column(session, company, "vat_has_eu_trade"), await column(session, company, "periodisk_sammanstallning_enabled")) == (False, False)

  async def test_still_rejects_explicitly_enabling_the_eu_sales_list_without_eu_trade(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag", vat_registered=True, vat_number="SE556012579001", moms_period="quarterly", vat_has_eu_trade=False)
    assert (await put(client, {"periodisk_sammanstallning_enabled": True})).status_code == 400

  @needs_tax
  async def test_does_not_regenerate_tax_deadlines_when_the_company_already_has_some(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, regenerate: Regenerations
  ) -> None:
    await stored(session, company, entity_type="aktiebolag")
    await system_deadlines(session, user, company, 12)
    assert (await put(client, {"company_name": "Unchanged Tax"})).status_code == 200
    assert regenerate.calls == []

  async def test_returns_400_when_reminder_thresholds_are_not_increasing(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await stored(session, company, reminder_days_level_1=15, reminder_days_level_2=30, reminder_days_level_3=45)
    assert (await put(client, {"reminder_days_level_1": 30, "reminder_days_level_2": 20, "reminder_days_level_3": 45})).status_code == 400
    assert await column(session, company, "reminder_days_level_1") == 15

  async def test_rejects_quarterly_vat_when_the_vat_taxable_base_is_above_40_million(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    await stored(
      session, company, entity_type="aktiebolag", vat_registered=True, vat_number="SE556012579001", moms_period="quarterly", vat_taxable_base_over_40m=False
    )
    assert (await put(client, {"vat_taxable_base_over_40m": True})).status_code == 400
    assert await column(session, company, "vat_taxable_base_over_40m") is False

  @needs_tax
  async def test_allows_eu_trade_changes_with_quarterly_vat_and_regenerates_deadlines(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, regenerate: Regenerations
  ) -> None:
    await stored(
      session,
      company,
      entity_type="aktiebolag",
      vat_registered=True,
      vat_number="SE556012579001",
      moms_period="quarterly",
      vat_taxable_base_over_40m=False,
      vat_has_eu_trade=False,
    )
    assert (await put(client, {"vat_has_eu_trade": True})).status_code == 200
    assert len(regenerate.calls) == 1

  @needs_tax
  async def test_returns_404_when_the_settings_row_does_not_exist(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
    assert (await put(client, {"reminder_days_level_1": 10})).status_code == 404

  async def test_blocks_a_vacation_year_basis_change_while_open_balances_exist(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, salary_vacation_year_basis="calendar")
    await open_vacation_balances(session, user, company, 2)
    assert (await put(client, {"salary_vacation_year_basis": "statutory_apr_mar"})).status_code == 400
    assert await column(session, company, "salary_vacation_year_basis") == "calendar"

  async def test_fails_closed_when_the_open_balances_guard_query_errors(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await stored(session, company, salary_vacation_year_basis="calendar")

    async def broken(*args: Any, **kwargs: Any) -> int:
      raise RuntimeError("connection reset")

    monkeypatch.setattr(settings_service, "count_open_vacation_balances", broken)
    assert (await put(client, {"salary_vacation_year_basis": "statutory_apr_mar"})).status_code == 500
    assert await column(session, company, "salary_vacation_year_basis") == "calendar"

  @needs_tax
  async def test_accepts_the_oresavrundning_toggle(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await stored(session, company)
    res = await put(client, {"salary_net_rounding": True})
    assert res.status_code == 200
    assert res.json()["data"]["salary_net_rounding"] is True

  async def test_rejects_a_non_boolean_oresavrundning_value(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await stored(session, company)
    assert (await put(client, {"salary_net_rounding": "yes"})).status_code == 400

  @needs_tax
  async def test_still_saves_the_superseded_bank_app_payment_qr_switch(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await stored(session, company)
    res = await put(client, {"invoice_show_payment_qr": True})
    assert res.status_code == 200
    assert res.json()["data"]["invoice_show_payment_qr"] is True
    assert await column(session, company, "invoice_show_payment_qr") is True

  async def test_rejects_a_non_boolean_bank_app_payment_qr_switch(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await stored(session, company)
    assert (await put(client, {"invoice_show_payment_qr": "on"})).status_code == 400

  @needs_tax
  async def test_accepts_the_invoice_qr_mode(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await stored(session, company)
    res = await put(client, {"invoice_qr_mode": "swish"})
    assert res.status_code == 200
    assert res.json()["data"]["invoice_qr_mode"] == "swish"
    assert await column(session, company, "invoice_qr_mode") == "swish"

  async def test_rejects_an_invoice_qr_mode_that_is_not_one_of_the_modes(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await stored(session, company)
    for value in ("all", None, True):
      assert (await put(client, {"invoice_qr_mode": value})).status_code == 400, value

  @needs_tax
  async def test_accepts_the_payslip_section_switches(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await stored(session, company)
    res = await put(client, {"salary_payslip_show_employer_cost": False, "salary_payslip_show_breakdown": False})
    assert res.status_code == 200
    assert (res.json()["data"]["salary_payslip_show_employer_cost"], res.json()["data"]["salary_payslip_show_breakdown"]) == (False, False)

  async def test_rejects_a_non_boolean_payslip_section_switch(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await stored(session, company)
    assert (await put(client, {"salary_payslip_show_breakdown": "hide"})).status_code == 400

  @needs_tax
  async def test_allows_a_bank_details_save_when_stored_vat_state_is_incomplete(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag", vat_registered=True, vat_number=None, moms_period="quarterly")
    await system_deadlines(session, user, company, 5)
    assert (await put(client, {"bank_name": "Testbanken", "bankgiro": "223-8194"})).status_code == 200

  async def test_still_rejects_enabling_vat_registration_without_a_vat_number(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await stored(session, company, entity_type="aktiebolag", vat_registered=False, vat_number=None, moms_period="quarterly")
    res = await put(client, {"vat_registered": True})
    assert res.status_code == 400
    assert "Momsregistreringsnummer" in res.json()["error"]

  async def test_rejects_clearing_the_vat_number_while_the_company_stays_registered(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag", vat_registered=True, vat_number="SE556012579001", moms_period="quarterly")
    res = await put(client, {"vat_number": None})
    assert res.status_code == 400
    assert "Momsregistreringsnummer" in res.json()["error"]

  async def test_rejects_clearing_the_moms_period_while_the_company_stays_registered(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag", vat_registered=True, vat_number="SE556012579001", moms_period="quarterly")
    res = await put(client, {"moms_period": None})
    assert res.status_code == 400
    assert "Momsperiod" in res.json()["error"]

  async def test_rejects_enabling_periodisk_sammanstallning_while_the_vat_registration_is_incomplete(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag", vat_registered=True, vat_number=None, moms_period="quarterly", vat_has_eu_trade=True)
    res = await put(client, {"periodisk_sammanstallning_enabled": True})
    assert res.status_code == 400
    assert "Momsregistreringsnummer" in res.json()["error"]

  @needs_tax
  async def test_allows_an_unrelated_save_when_a_stored_40m_period_conflict_already_exists(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(
      session, company, entity_type="aktiebolag", vat_registered=True, vat_number="SE556012579001", moms_period="quarterly", vat_taxable_base_over_40m=True
    )
    await system_deadlines(session, user, company, 5)
    assert (await put(client, {"company_name": "Testbolaget AB"})).status_code == 200
