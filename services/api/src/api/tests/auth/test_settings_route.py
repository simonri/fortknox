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
from api.tests.port_manifest import behind_pin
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


# ── The f55bc8614 pin's new cases (tenancy.delta.02) ───────────────────────────────────────────────────────────────
# Most of them test lib/company/settings-service.ts at the pin (tenancy.delta.07) or the settings fields
# lib/api/schemas.ts gained (platform.delta.03): behind_pin on that row until its chunk closes, and the saves among
# them still wait for tax's deadline helpers (needs_tax).

SERVICE_AT_PIN = behind_pin("files", "src/lib/company/settings-service.ts", "the settings save's rules at the pin (tenancy.delta.07)")
SCHEMA_AT_PIN = behind_pin("files", "src/lib/api/schemas.ts", "UpdateSettingsSchema's fields at the pin (platform.delta.03)")
needs_withdraw = pytest.mark.needs_stub("api.invoices.service.withdraw_pending_reminder_batches")


async def pending_reminder_batch(session: AsyncSession, user: User, company_id: UUID) -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO pending_operations (company_id, user_id, operation_type, status, title, params)
        VALUES (:c, :u, 'reminder_daily_batch', 'pending', 'Påminnelser', '{}'::jsonb) RETURNING id
      """),
      {"c": company_id, "u": user.id},
    )
  ).scalar_one()


async def operation(session: AsyncSession, operation_id: UUID) -> Any:
  return (await session.execute(text("SELECT * FROM pending_operations WHERE id = :id"), {"id": operation_id})).mappings().one()


class TestTurningRemindersOff:
  """accounted#104: a pending reminder batch can no longer be approved once reminders are off; it used to wait in Att
  göra for the next cron sweep."""

  @needs_withdraw
  @needs_tax
  async def test_withdraws_the_companys_pending_reminder_batch_as_the_cron_would(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, send_invoice_reminders=True)
    await system_deadlines(session, user, company, 5)
    batch = await pending_reminder_batch(session, user, company)
    assert (await put(client, {"send_invoice_reminders": False})).status_code == 200
    row = await operation(session, batch)
    assert (row["status"], row["rejection_category"], row["result_data"]) == ("rejected", "superseded", {"auto_rejected": True, "reason": "reminders_off"})

  @needs_tax
  async def test_leaves_the_batch_alone_when_reminders_stay_on_or_were_off_already(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.invoices import service as invoices

    withdrawals: list[Any] = []

    async def withdraw(*args: Any) -> int:
      withdrawals.append(args)
      return 0

    monkeypatch.setattr(invoices, "withdraw_pending_reminder_batches", withdraw)
    await stored(session, company, send_invoice_reminders=True, reminder_days_level_1=15, reminder_days_level_2=30, reminder_days_level_3=45)
    await system_deadlines(session, user, company, 5)
    assert (await put(client, {"reminder_days_level_1": 10})).status_code == 200
    await stored(session, company, send_invoice_reminders=False)
    assert (await put(client, {"send_invoice_reminders": False})).status_code == 200
    assert withdrawals == []

  @needs_tax
  async def test_still_saves_when_the_withdrawal_fails_the_cron_sweeps_behind_it(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.invoices import service as invoices

    async def withdraw(*_args: Any) -> int:
      raise RuntimeError("boom")

    monkeypatch.setattr(invoices, "withdraw_pending_reminder_batches", withdraw)
    await stored(session, company, send_invoice_reminders=True)
    await system_deadlines(session, user, company, 5)
    res = await put(client, {"send_invoice_reminders": False})
    assert res.status_code == 200
    assert res.json()["data"]["send_invoice_reminders"] is False


IDENTITY = {
  "entity_type": "aktiebolag",
  "company_name": "Gamla Bolaget AB",
  "org_number": "5566778899",
  "address_line1": "Storgatan 1",
  "address_line2": None,
  "postal_code": "111 22",
  "city": "Stockholm",
  "country": "SE",
  "vat_registered": True,
  "vat_number": "SE556677889901",
  "moms_period": "quarterly",
}


class StripeCustomer:
  """The company's Stripe customer (crm#1378), as the TS mocked getStripe(): customers.update, listTaxIds (it already
  has one tax ID) and createTaxId."""

  def __init__(self) -> None:
    self.updates: list[tuple[str, dict[str, Any]]] = []
    self.created_tax_ids: list[Any] = []
    self.fail = False
    self.customers = self

  async def update(self, customer_id: str, params: dict[str, Any]) -> dict[str, Any]:
    if self.fail:
      raise RuntimeError("stripe down")
    self.updates.append((customer_id, params))
    return {}

  async def list_tax_ids(self, _customer_id: str) -> dict[str, Any]:
    return {"data": [{"id": "txi_1"}]}

  async def create_tax_id(self, *args: Any) -> dict[str, Any]:
    self.created_tax_ids.append(args)
    return {}


@pytest.fixture
def stripe_customer(monkeypatch: pytest.MonkeyPatch) -> StripeCustomer:
  from api.billing import service as billing

  fake = StripeCustomer()
  monkeypatch.setattr(billing, "get_stripe", lambda: fake)
  return fake


class TestCompanyIdentityOnItsStripeCustomer:
  """crm#1378: the identity reached the Stripe customer once, at checkout, so a company that changed its details kept
  getting renewal invoices made out to the old ones."""

  async def rename(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> httpx.Response:
    await stored(session, company, **IDENTITY)
    await system_deadlines(session, user, company, 5)
    await session.execute(text("INSERT INTO company_subscriptions (company_id, stripe_customer_id) VALUES (:c, 'cus_1')"), {"c": company})
    return await put(client, {"company_name": "Nya Bolaget AB"})

  @SERVICE_AT_PIN
  @needs_tax
  async def test_writes_a_changed_company_name_onto_the_stripe_customer(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, stripe_customer: StripeCustomer
  ) -> None:
    assert (await self.rename(client, session, user, company)).status_code == 200
    assert stripe_customer.updates[0][0] == "cus_1"
    assert {"name": "Nya Bolaget AB", "business_name": "Nya Bolaget AB"}.items() <= stripe_customer.updates[0][1].items()
    # The tax ID it already has is kept.
    assert stripe_customer.created_tax_ids == []

  @SERVICE_AT_PIN
  @needs_tax
  async def test_still_saves_when_stripe_refuses_the_update(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, stripe_customer: StripeCustomer
  ) -> None:
    stripe_customer.fail = True
    res = await self.rename(client, session, user, company)
    assert res.status_code == 200
    assert res.json()["data"]["company_name"] == "Nya Bolaget AB"

  @needs_tax
  async def test_leaves_stripe_alone_when_no_identity_column_changed(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, stripe_customer: StripeCustomer
  ) -> None:
    await stored(session, company, **IDENTITY, mileage_enabled=False)
    await system_deadlines(session, user, company, 5)
    assert (await put(client, {"mileage_enabled": True})).status_code == 200
    assert stripe_customer.updates == []


class TestEnglishFinePrint:
  """crm#1735: the English fine print beside the Swedish one."""

  @SCHEMA_AT_PIN
  @needs_tax
  async def test_saves_the_english_late_fee_and_payment_terms_texts_and_clears_one_with_null(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, entity_type="enskild_firma", invoice_credit_terms_text_en="Pay in 30 days.")
    await system_deadlines(session, user, company, 5)
    res = await put(client, {"invoice_late_fee_text_en": "Interest is charged on late payments.", "invoice_credit_terms_text_en": None})
    assert res.status_code == 200
    assert res.json()["data"]["invoice_late_fee_text_en"] == "Interest is charged on late payments."
    assert await column(session, company, "invoice_credit_terms_text_en") is None

  @SCHEMA_AT_PIN
  async def test_rejects_an_english_fine_print_text_that_is_not_a_string(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await stored(session, company, entity_type="enskild_firma")
    for body in ({"invoice_late_fee_text_en": 42}, {"invoice_credit_terms_text_en": {"en": "Pay in 30 days."}}):
      assert (await put(client, body)).status_code == 400, body
    assert await column(session, company, "invoice_late_fee_text_en") is None


async def issued_invoice(session: AsyncSession, user: User, company_id: UUID, invoice_number: str) -> None:
  customer_id = (
    await session.execute(
      text("INSERT INTO customers (company_id, user_id, name, customer_type) VALUES (:c, :u, 'Kund AB', 'swedish_business') RETURNING id"),
      {"c": company_id, "u": user.id},
    )
  ).scalar_one()
  await session.execute(
    text("""
      INSERT INTO invoices (company_id, user_id, customer_id, invoice_number, invoice_date, due_date, status, currency, subtotal, vat_amount, total)
      VALUES (:c, :u, :cu, :n, '2026-01-10', '2026-02-09', 'sent', 'SEK', 100, 25, 125)
    """),
    {"c": company_id, "u": user.id, "cu": customer_id, "n": invoice_number},
  )


class TestInvoiceNumberSeries:
  """ML 17 kap 24 § p. 2: a next number the series already has, or one under its highest number, would fill a hole in
  the series or restart it."""

  @SERVICE_AT_PIN
  async def test_refuses_a_next_invoice_number_the_series_already_has_naming_the_number_to_use(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag", invoice_prefix=None, next_invoice_number=669)
    await issued_invoice(session, user, company, "668")
    res = await put(client, {"next_invoice_number": 667})
    assert res.status_code == 400
    assert "upp till 668" in res.json()["error"]
    assert "669 eller högre" in res.json()["error"]
    assert await column(session, company, "next_invoice_number") == 669

  @needs_tax
  async def test_accepts_a_next_invoice_number_past_the_highest_one_in_the_series(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag", invoice_prefix=None, next_invoice_number=1)
    await issued_invoice(session, user, company, "668")
    await system_deadlines(session, user, company, 5)
    assert (await put(client, {"next_invoice_number": 669})).status_code == 200

  @needs_tax
  async def test_judges_a_new_prefix_as_its_own_series(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await stored(session, company, entity_type="aktiebolag", invoice_prefix=None, next_invoice_number=1)
    await issued_invoice(session, user, company, "668")
    await system_deadlines(session, user, company, 5)
    assert (await put(client, {"invoice_prefix": "F"})).status_code == 200
    assert await column(session, company, "invoice_prefix") == "F"

  @needs_tax
  async def test_leaves_the_series_alone_when_the_save_keeps_the_prefix_and_the_next_number(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    # A company an import left behind can still save other settings: the first issue asks where the series continues.
    await stored(session, company, entity_type="aktiebolag", invoice_prefix=None, next_invoice_number=1)
    await issued_invoice(session, user, company, "668")
    await system_deadlines(session, user, company, 5)
    assert (await put(client, {"company_name": "Nytt namn", "invoice_prefix": "", "next_invoice_number": 1})).status_code == 200


class TestBankPaymentFileIds:
  """Swedbank's payment-file ids and Nordea's Signer ID and agreement id (crm#1530): who the bank sees as the sender
  and which agreement it debits under, so owner/admin only."""

  @SCHEMA_AT_PIN
  @needs_tax
  async def test_saves_the_swedbank_payment_file_ids_normalised_for_an_admin(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag")
    await as_role(session, user, company, "admin")
    await system_deadlines(session, user, company, 5)
    res = await put(client, {"swedbank_signer_id": "123456789-ori-0001", "swedbank_corporate_pay_id": " 123456789 CPO 0001 "})
    assert res.status_code == 200
    assert await column(session, company, "swedbank_signer_id") == "123456789ORI0001"
    assert await column(session, company, "swedbank_corporate_pay_id") == "123456789CPO0001"

  @SCHEMA_AT_PIN
  @needs_tax
  async def test_clears_a_swedbank_payment_file_id_sent_empty(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await stored(session, company, entity_type="aktiebolag", swedbank_signer_id="123456789ORI0001")
    await system_deadlines(session, user, company, 5)
    assert (await put(client, {"swedbank_signer_id": ""})).status_code == 200
    assert await column(session, company, "swedbank_signer_id") is None

  @SCHEMA_AT_PIN
  async def test_rejects_a_swedbank_id_that_is_not_in_swedbank_format_naming_the_format(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag")
    res = await put(client, {"swedbank_signer_id": "5566778899"})
    assert res.status_code == 400
    assert "123456789ORI0001" in res.text
    assert await column(session, company, "swedbank_signer_id") is None

  @SCHEMA_AT_PIN
  async def test_rejects_swedbanks_iso_1_0_agreement_number_saying_what_it_is_and_what_to_use_instead(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag")
    res = await put(client, {"swedbank_signer_id": "06 5566778899 B001"})
    assert res.status_code == 400
    assert "avtalsnummer för ISO 20022 1.0" in res.text
    assert "Betala via banken" in res.text

  async def test_rejects_swedbank_payment_file_id_changes_from_a_regular_member(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag")
    await as_role(session, user, company, "member")
    res = await put(client, {"swedbank_corporate_pay_id": "123456789CPO0001"})
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "FORBIDDEN"
    assert await column(session, company, "swedbank_corporate_pay_id") is None

  @SCHEMA_AT_PIN
  @needs_tax
  async def test_saves_the_nordea_signer_id_normalised_for_an_admin(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await stored(session, company, entity_type="aktiebolag")
    await as_role(session, user, company, "admin")
    await system_deadlines(session, user, company, 5)
    assert (await put(client, {"nordea_signer_id": "nb 10000-123456"})).status_code == 200
    assert await column(session, company, "nordea_signer_id") == "NB10000123456"

  async def test_rejects_a_nordea_signer_id_change_from_a_regular_member(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag")
    await as_role(session, user, company, "member")
    res = await put(client, {"nordea_signer_id": "NB10000123456"})
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "FORBIDDEN"
    assert await column(session, company, "nordea_signer_id") is None

  @SCHEMA_AT_PIN
  async def test_rejects_a_nordea_signer_id_with_other_characters_than_letters_and_digits(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag")
    res = await put(client, {"nordea_signer_id": "NB1000/0123"})
    assert res.status_code == 400
    assert "bokstäver och siffror" in res.text

  @SCHEMA_AT_PIN
  @needs_tax
  async def test_saves_the_nordea_agreement_id_normalised_for_an_admin(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag")
    await as_role(session, user, company, "admin")
    await system_deadlines(session, user, company, 5)
    assert (await put(client, {"nordea_agreement_id": " nb-123 456 "})).status_code == 200
    assert await column(session, company, "nordea_agreement_id") == "NB123456"

  async def test_rejects_a_nordea_agreement_id_change_from_a_regular_member(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag")
    await as_role(session, user, company, "member")
    res = await put(client, {"nordea_agreement_id": "NB123456"})
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "FORBIDDEN"
    assert await column(session, company, "nordea_agreement_id") is None

  @SCHEMA_AT_PIN
  async def test_rejects_a_nordea_agreement_id_with_other_characters_than_letters_and_digits(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag")
    res = await put(client, {"nordea_agreement_id": "NB/123456"})
    assert res.status_code == 400
    assert "Avtals-ID får bara innehålla bokstäver och siffror" in res.text


class TestOcrLengthDigitAndSendOrder:
  @SCHEMA_AT_PIN
  @needs_tax
  async def test_accepts_the_ocr_length_digit_switch(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await stored(session, company)
    await system_deadlines(session, user, company, 5)
    res = await put(client, {"invoice_ocr_length_digit": True})
    assert res.status_code == 200
    assert res.json()["data"]["invoice_ocr_length_digit"] is True

  @SCHEMA_AT_PIN
  async def test_rejects_an_ocr_length_digit_switch_that_is_not_a_boolean(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await stored(session, company)
    assert (await put(client, {"invoice_ocr_length_digit": "yes"})).status_code == 400

  @pytest.mark.parametrize("value", [["kivra", "email"], None])
  @SCHEMA_AT_PIN
  @needs_tax
  async def test_accepts_the_send_order(self, value: Any, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await stored(session, company)
    await system_deadlines(session, user, company, 5)
    res = await put(client, {"invoice_send_order": value})
    assert res.status_code == 200
    assert res.json()["data"]["invoice_send_order"] == value

  @SCHEMA_AT_PIN
  async def test_rejects_a_send_order_with_an_unknown_way_a_duplicate_or_no_way(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await stored(session, company)
    for value in (["fax"], ["email", "email"], []):
      assert (await put(client, {"invoice_send_order": value})).status_code == 400, value


UNANSWERED_EMPLOYER = {"entity_type": "aktiebolag", "pays_salaries": False, "employer_registered": None, "employer_seasonal": False}


class TestEmployerFlags:
  @needs_tax
  async def test_a_save_without_employer_registered_leaves_it_out_of_the_write_so_an_unanswered_flag_stays_null(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, regenerate: Regenerations
  ) -> None:
    await stored(session, company, **UNANSWERED_EMPLOYER)
    assert (await put(client, {"salary_pay_day": 27, "pays_salaries": False, "employer_seasonal": False})).status_code == 200
    assert await column(session, company, "employer_registered") is None
    assert await column(session, company, "salary_pay_day") == 27
    assert regenerate.calls[0][2]["employer_registered"] is None

  @needs_tax
  async def test_writes_an_explicit_false_and_seasonal_goes_off_with_it(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, **{**UNANSWERED_EMPLOYER, "pays_salaries": True, "employer_registered": True, "employer_seasonal": True})
    await system_deadlines(session, user, company, 5)
    assert (await put(client, {"employer_registered": False, "employer_seasonal": True})).status_code == 200
    assert (await column(session, company, "employer_registered"), await column(session, company, "employer_seasonal")) == (False, False)

  @needs_tax
  async def test_writes_an_explicit_true_over_an_unanswered_flag(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await stored(session, company, **UNANSWERED_EMPLOYER)
    await system_deadlines(session, user, company, 5)
    res = await put(client, {"pays_salaries": False, "employer_registered": True, "employer_seasonal": False})
    assert res.status_code == 200
    assert res.json()["data"]["employer_registered"] is True

  async def test_returns_400_for_an_employer_registered_that_is_not_a_boolean_and_writes_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    await stored(session, company, **UNANSWERED_EMPLOYER)
    assert (await put(client, {"employer_registered": "yes"})).status_code == 400
    assert await column(session, company, "employer_registered") is None


async def company_org_number(session: AsyncSession, company_id: UUID) -> Any:
  return (await session.execute(text("SELECT org_number FROM companies WHERE id = :c"), {"c": company_id})).scalar_one()


class TestOrgNumber:
  """crm#1206: the company's own org number is writable while no valid one is stored (either copy), never replaced
  once one is (lib/company/org-number-rule.ts)."""

  @SERVICE_AT_PIN
  @needs_tax
  async def test_fills_in_an_empty_org_number_after_onboarding_on_both_copies_as_ten_digits(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag", org_number=None)
    await system_deadlines(session, user, company, 5)
    res = await put(client, {"org_number": "556012-5790"})
    assert res.status_code == 200
    assert res.json()["data"]["org_number"] == "5560125790"
    assert await company_org_number(session, company) == "5560125790"

  @SERVICE_AT_PIN
  @needs_tax
  async def test_fixes_a_stored_number_with_a_wrong_check_digit(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await session.execute(text("UPDATE companies SET entity_type = 'enskild_firma', org_number = '1212121213' WHERE id = :c"), {"c": company})
    await stored(session, company, entity_type="enskild_firma", org_number="121212-1213")
    await system_deadlines(session, user, company, 5)
    assert (await put(client, {"org_number": "19121212-1212"})).status_code == 200
    assert await column(session, company, "org_number") == "1212121212"

  @SERVICE_AT_PIN
  async def test_refuses_to_replace_a_valid_number_409_and_writes_nothing(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await stored(session, company, entity_type="aktiebolag", onboarding_complete=False, org_number="556012-5790")
    res = await put(client, {"org_number": "202100-5489", "city": "Malmö"})
    assert res.status_code == 409
    assert res.json()["error"] == "Företaget har redan ett giltigt organisationsnummer, och det kan inte ändras."
    assert (await column(session, company, "org_number"), await column(session, company, "city")) == ("556012-5790", None)

  @SERVICE_AT_PIN
  async def test_refuses_a_number_with_a_wrong_check_digit_400(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await stored(session, company, entity_type="aktiebolag", org_number="")
    res = await put(client, {"org_number": "556012-5791"})
    assert res.status_code == 400
    assert res.json()["error"].startswith("Organisationsnumret är inte giltigt")
    assert await column(session, company, "org_number") == ""

  @SERVICE_AT_PIN
  async def test_refuses_a_personnummer_for_an_aktiebolag_400(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await stored(session, company, entity_type="aktiebolag", org_number=None)
    assert (await put(client, {"org_number": "121212-1212"})).status_code == 400
    assert await column(session, company, "org_number") is None

  @needs_tax
  async def test_a_save_that_sends_the_stored_value_back_changes_nothing_about_it_valid_or_not(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, entity_type="aktiebolag", org_number="saknas")
    await system_deadlines(session, user, company, 5)
    assert (await put(client, {"org_number": "saknas", "city": "Malmö"})).status_code == 200
    assert (await column(session, company, "org_number"), await column(session, company, "city")) == ("saknas", "Malmö")

  @SERVICE_AT_PIN
  async def test_returns_404_when_the_company_has_no_settings_row(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    assert (await put(client, {"org_number": "556012-5790"})).status_code == 404
    assert await company_org_number(session, company) is None

  async def test_returns_400_for_an_org_number_that_is_not_a_string(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await stored(session, company, entity_type="aktiebolag", org_number=None)
    assert (await put(client, {"org_number": 5560125790})).status_code == 400


async def posted_verifikat_this_year(session: AsyncSession, user: User, company_id: UUID) -> None:
  """A fiscal year 2026 with one posted verifikat in it (the shared pg fixture: draft, lines, then posted)."""
  from api.tests.fixtures.pg import Seeded, insert_fiscal_period, insert_posted_journal_entry

  period_id = await insert_fiscal_period(session, user.id, company_id)
  await insert_posted_journal_entry(session, Seeded(user_id=user.id, company_id=company_id, fiscal_period_id=period_id), voucher_number=1)


async def guard_bypass_records(session: AsyncSession, company_id: UUID) -> list[Any]:
  return list(
    (
      await session.execute(text("SELECT * FROM audit_log WHERE company_id = :c AND action = 'GUARD_BYPASSED' ORDER BY created_at"), {"c": company_id})
    ).mappings()
  )


class TestAccountingMethodMidYear:
  """PH 187 / crm#1303: the accounting method rule is the service's, so the settings page gets the same one as the API
  and MCP doors."""

  @SERVICE_AT_PIN
  async def test_refuses_a_switch_in_a_fiscal_year_with_posted_verifikat_when_no_reason_is_given(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, accounting_method="accrual")
    await posted_verifikat_this_year(session, user, company)
    res = await put(client, {"accounting_method": "cash"})
    assert res.status_code == 409
    assert "rättelse" in res.json()["error"]
    assert await column(session, company, "accounting_method") == "accrual"
    assert await guard_bypass_records(session, company) == []

  @SERVICE_AT_PIN
  @needs_tax
  async def test_saves_a_stated_correction_and_records_the_reason_in_audit_log(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, accounting_method="accrual")
    await posted_verifikat_this_year(session, user, company)
    await system_deadlines(session, user, company, 5)
    res = await put(client, {"accounting_method": "cash", "accounting_method_correction_reason": "Fel metod valdes vid inflyttningen"})
    assert res.status_code == 200
    assert (await column(session, company, "accounting_method"), await column(session, company, "defer_invoice_booking")) == ("cash", False)
    [record] = await guard_bypass_records(session, company)
    assert record["user_id"] == user.id
    assert {"guard": "accounting_method_mid_year", "from": "accrual", "to": "cash"}.items() <= record["new_state"].items()

  @needs_tax
  async def test_leaves_an_unchanged_method_alone_no_fiscal_year_read_no_record(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await stored(session, company, accounting_method="accrual")
    await system_deadlines(session, user, company, 5)
    assert (await put(client, {"accounting_method": "accrual", "default_voucher_series": "A"})).status_code == 200
    assert await guard_bypass_records(session, company) == []
