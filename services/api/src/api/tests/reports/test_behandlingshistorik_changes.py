"""Port of src/lib/reports/__tests__/behandlingshistorik.test.ts, the events of the audited tables beside the verifikat: chart,
settings, periods, access, rules, attest, payroll, connections and the links of bank and skattekonto rows."""

import re
from typing import Any

import pytest
from api.reports.behandlingshistorik import collapse_bursts, sort_events
from api.reports.behandlingshistorik_audit import NormaliseContext, audit_row_to_event
from api.reports.behandlingshistorik_labels import AUDITED_TABLES, EMPLOYEE_PAY_FIELDS
from api.reports.behandlingshistorik_values import format_actor_label
from api.tests.reports.behandlingshistorik_rows import LABELS, NBSP, USER_ACTOR, audit_event, audit_row, has, silent
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class TestSystemChanges:
  def test_the_chart_of_accounts(self) -> None:
    account = {"account_number": "6540", "account_name": "IT-tjänster", "default_vat_code": "25"}
    created = audit_event("chart_of_accounts", "INSERT", None, {**account, "account_type": "expense"})
    assert has(created, category="kontoplan", code="account.created", object="6540 IT-tjänster", details=["Typ: expense", "Momskod: 25"])
    updated = audit_event("chart_of_accounts", "UPDATE", {**account, "updated_at": "x"}, {**account, "account_name": "Programvaror", "updated_at": "y"})
    assert updated["details"] == ["Namn: IT-tjänster → Programvaror"]
    assert silent("chart_of_accounts", "UPDATE", {"account_number": "6540", "sort_order": 1}, {"account_number": "6540", "sort_order": 2})
    assert audit_event("chart_of_accounts", "DELETE", account)["code"] == "account.deleted"

  def test_only_processing_relevant_settings_produce_an_event(self) -> None:
    assert silent("company_settings", "UPDATE", {"next_invoice_number": 10}, {"next_invoice_number": 11})
    event = audit_event(
      "company_settings",
      "UPDATE",
      {"moms_period": "quarterly", "accounting_method": "invoice", "invoice_footer_text": "a"},
      {"moms_period": "yearly", "accounting_method": "invoice", "invoice_footer_text": "b"},
    )
    assert has(event, category="installningar", code="settings.updated", details=["Momsperiod: Kvartal → Helår"])

  def test_a_lock_date_the_automatic_lock_moved_names_the_nightly_job(self) -> None:
    # user_id is the settings row's own user, who did nothing here.
    event = audit_event(
      "company_settings",
      "UPDATE",
      {"bookkeeping_locked_through": "2025-12-31", "auto_lock_period_days": 30},
      {"bookkeeping_locked_through": "2026-09-30", "auto_lock_period_days": 30},
      actor_type="cron",
      actor_label="cron.bookkeeping_auto_lock",
    )
    assert event["details"] == ["Bokföringen låst till och med: 2025-12-31 → 2026-09-30"]
    assert format_actor_label(event["actor"], LABELS) == "Schemalagd körning: cron.bookkeeping_auto_lock"

  def test_fiscal_periods_locked_closed_unlocked_and_closed_externally(self) -> None:
    lock = audit_event("fiscal_periods", "LOCK_PERIOD", None, {"name": "RÅ 2025"})
    assert has(lock, category="period", code="period.locked", object="RÅ 2025")
    assert audit_event("fiscal_periods", "CLOSE_PERIOD", None, {"name": "RÅ 2025"})["code"] == "period.closed"
    named = "RÅ 2025 (2025-01-01 to 2025-12-31)"
    unlock = audit_event("fiscal_periods", "UPDATE", {"locked_at": "2026-01-01T00:00:00Z"}, {"locked_at": None}, description=f"Period unlocked: {named}")
    assert has(unlock, code="period.unlocked", object=named)
    external = audit_event(
      "fiscal_periods",
      "UPDATE",
      {"is_closed": False, "closed_at": None, "locked_at": None},
      {"is_closed": True, "closed_at": "x", "closed_externally": True, "locked_at": "y"},
    )
    assert external["code"] == "period.closed_externally"

  def test_api_keys(self) -> None:
    created = audit_event("api_keys", "INSERT", None, {"name": "Zapier", "scopes": ["read", "write"]})
    assert has(created, category="atkomst", code="api_key.created", object="Zapier", details=["Behörigheter: read, write"])
    revoked = audit_event("api_keys", "UPDATE", {"name": "Zapier", "revoked_at": None}, {"name": "Zapier", "revoked_at": "now"})
    assert revoked["code"] == "api_key.revoked"
    assert silent("api_keys", "UPDATE", {"name": "Zapier", "request_count": 1}, {"name": "Zapier", "request_count": 2})

  def test_service_accounts_as_the_credential_that_acted(self) -> None:
    account = {"name": "Nattlig synk", "revoked_at": None}
    created = audit_event("service_accounts", "INSERT", None, account, actor_type="api_key", actor_label="Ägarens nyckel")
    assert has(created, category="atkomst", code="service_account.created", event="Tjänstekonto skapat", object="Nattlig synk")
    assert created["actor"] == {"type": "api_key", "user_id": "user-1", "actor_label": "Ägarens nyckel"}
    revoked = audit_event("service_accounts", "UPDATE", account, {**account, "revoked_at": "2026-10-16T10:00:00Z"})
    assert has(revoked, code="service_account.revoked", event="Tjänstekonto återkallat")

  def test_a_package_switched_on_or_off_is_a_settings_line_and_a_capability_key_is_not(self) -> None:
    payroll = {"capability_key": "package:payroll", "enabled": True, "source": "suggestion"}
    on = audit_event("company_capability_config", "INSERT", None, payroll, actor_type="api_key", actor_label="Claude")
    assert has(on, category="installningar", code="package.switched_on", event="Paket påslaget", object="Lön", details=["Källa: godkänt förslag"])
    assert on["actor"] == {"type": "api_key", "user_id": "user-1", "actor_label": "Claude"}
    assets = {"capability_key": "package:assets", "enabled": True, "source": "suggestion"}
    off = audit_event("company_capability_config", "UPDATE", assets, {**assets, "enabled": False, "source": "company"})
    assert has(off, code="package.switched_off", event="Paket avstängt", object="Inventarier", details=["Källa: företagets eget val"])
    assert silent("company_capability_config", "UPDATE", None, {"capability_key": "ai", "enabled": False})

  def test_the_companys_own_data_choices_are_settings_lines_too(self) -> None:
    def chosen(action: str, key: str, *, enabled: bool) -> Any:
      return audit_event("company_capability_config", action, None, {"capability_key": key, "enabled": enabled, "source": "company"})

    ai_off = chosen("INSERT", "ai", enabled=False)
    assert has(ai_off, category="installningar", code="data_choice.switched_off", event="Inställning avstängd", object="AI-bearbetning")
    assert ai_off["details"] == ["Källa: företagets eget val"]
    contribution = chosen("INSERT", "data:contribution", enabled=True)
    assert has(contribution, code="data_choice.switched_on", object="Innehåll till utvärdering och förbättring")
    pooling = chosen("UPDATE", "data:pooling", enabled=False)
    assert has(pooling, object="Anonyma mönster delas", event="Inställning avstängd")

  def test_global_actions_land_in_ovrigt_whatever_the_table_and_registers_are_ignored(self) -> None:
    event = audit_event("webhooks", "SECURITY_EVENT", description="Signature mismatch", actor_type="system")
    assert has(event, category="ovrigt", code="security.event", details=["Signature mismatch"])
    assert silent("supplier_invoices", "INSERT", None, {"id": "x"})
    assert silent("document_attachments", "INSERT", None, {"file_name": "a.pdf"})
    assert audit_event("document_attachments", "DELETE", {"file_name": "a.pdf"})["code"] == "document.deleted"


class TestMailboxes:
  MAILBOX = {"email_address": "ekonomi@example.se", "provider": "gmail"}

  def test_shows_who_connected_which_mailbox_with_the_access_granted(self) -> None:
    scope = "https://www.googleapis.com/auth/gmail.readonly"
    assert has(
      audit_event("mail_connections", "INSERT", None, {**self.MAILBOX, "scopes": [scope]}),
      category="atkomst",
      code="mail_connection.connected",
      event="Brevlåda ansluten",
      object="ekonomi@example.se",
      details=[f"Behörighet: {scope}"],
      actor=USER_ACTOR,
    )

  def test_shows_a_disconnect_and_whether_the_provider_confirmed_it(self) -> None:
    assert has(
      audit_event("mail_connections", "DELETE", self.MAILBOX, {"provider_revocation": "revoked"}),
      category="atkomst",
      code="mail_connection.disconnected",
      event="Brevlåda frånkopplad",
      object="ekonomi@example.se",
      details=["Återkallad hos leverantören: ja"],
    )

  def test_shows_a_disconnect_written_before_the_outcome_was_recorded(self) -> None:
    assert has(audit_event("mail_connections", "DELETE", self.MAILBOX), code="mail_connection.disconnected", details=[])


class TestTheCollectionsConnection:
  BASE = {
    "display_name": "Acme Inkasso",
    "state": "connecting",
    "minimum_amount": 100,
    "default_start_step": "reminder",
    "clearing_account": "1689",
    "terms_version": None,
  }

  def updated(self, old: dict[str, Any], new: dict[str, Any], **values: Any) -> Any:
    return audit_event("collection_connections", "UPDATE", {**self.BASE, **old}, {**self.BASE, **new}, **values)

  def test_shows_the_consent_with_the_terms_version_read(self) -> None:
    assert has(
      audit_event("collection_connections", "INSERT", None, {**self.BASE, "catalogue_terms_version": "v3", "dpa_version": "p1"}),
      category="atkomst",
      code="collection_connection.consented",
      object="Acme Inkasso",
      details=["Villkor lästa och godkända i appen: version v3", "Personuppgiftsvillkor: version p1"],
      actor=USER_ACTOR,
    )

  def test_shows_activation_by_the_poll_as_the_system_and_the_end_with_the_person(self) -> None:
    activated = self.updated({}, {"state": "active"}, user_id=None, actor_id=None, actor_type="system")
    assert has(activated, code="collection_connection.activated", actor={"type": "system", "user_id": None, "actor_label": None})
    ended = self.updated({"state": "active"}, {"state": "disconnected"})
    assert has(ended, code="collection_connection.ended", event="Påminnelser och inkasso avslutat", actor=USER_ACTOR)

  def test_shows_accepted_terms_and_diffs_the_rules_with_readable_values(self) -> None:
    assert has(self.updated({}, {"terms_version": "v4"}), code="collection_connection.terms_accepted", details=["Version: v4"])
    assert has(
      self.updated({}, {"default_start_step": "collection", "clearing_account": "1688"}),
      category="installningar",
      code="collection_connection.updated",
      details=["Första steget: Påminnelse → Inkassokrav direkt", "Konto för inbetalningar via inkassobolaget: 1689 → 1688"],
    )
    assert silent("collection_connections", "UPDATE", self.BASE, {**self.BASE, "health": "degraded"})


class TestBehandlingsregler:
  def test_a_mapping_rule_names_the_rule_and_diffs_the_accounts(self) -> None:
    rule = {"rule_name": "Spotify", "debit_account": "6540"}
    assert has(audit_event("mapping_rules", "INSERT", None, rule), category="installningar", code="mapping_rule.created", object="Spotify")
    updated = audit_event("mapping_rules", "UPDATE", {**rule, "updated_at": "x"}, {**rule, "debit_account": "6212", "updated_at": "y"})
    assert has(updated, code="mapping_rule.updated", details=["Debetkonto: 6540 → 6212"])

  def test_a_bank_accounts_verifikationsserie_shows_and_sync_churn_does_not(self) -> None:
    card = {"name": "Företagskort", "ledger_account": "1931", "voucher_series": None, "balance": 100}
    updated = audit_event("cash_accounts", "UPDATE", card, {**card, "voucher_series": "M", "balance": 250})
    assert has(updated, category="installningar", code="cash_account.updated", object="Företagskort 1931")
    assert updated["details"] == ["Verifikationsserie: (tomt) → M"]
    assert silent("cash_accounts", "UPDATE", card, {**card, "balance": 250})

  def test_a_bank_account_turned_off_and_a_moved_primary_show_who_did_it(self) -> None:
    account = {"name": "Företagskonto", "ledger_account": "1930", "enabled": True, "is_primary": False}
    disabled = audit_event("cash_accounts", "UPDATE", account, {**account, "enabled": False})
    assert has(disabled, code="cash_account.updated", object="Företagskonto 1930", details=["Aktivt: Ja → Nej"])
    assert audit_event("cash_accounts", "UPDATE", account, {**account, "is_primary": True})["details"] == ["Primärt bankkonto: Nej → Ja"]
    # A write by the sync has no user: the report says the system did it.
    system = audit_event("cash_accounts", "UPDATE", {**account, "enabled": False}, account, user_id=None, actor_id=None, actor_type="system")
    assert has(system, actor={"type": "system", "user_id": None, "actor_label": None}, details=["Aktivt: Nej → Ja"])

  def test_a_removed_bank_account_names_the_unbooked_rows_that_went(self) -> None:
    account = {"id": "ca-1", "name": "Privatkonto", "ledger_account": "1931", "currency": "SEK"}
    removed = audit_event("cash_accounts", "DELETE", account, {"name": "Privatkonto", "deleted_transactions": 162, "released_underlag": 0})
    assert has(removed, category="installningar", code="cash_account.deleted", event="Bankkonto borttaget", object="Privatkonto 1931")
    assert removed["details"] == ["Obokförda transaktioner borttagna: 162"]

  def test_the_learning_columns_of_a_categorization_template_never_reach_the_report(self) -> None:
    template = {"counterparty_name": "Spotify AB", "debit_account": "6540"}
    learnt = {"occurrence_count": 5, "confidence": 0.9, "counterparty_aliases": ["SPOTIFY", "SPOTIFY STOCKHOLM 4711"]}
    assert silent("categorization_templates", "UPDATE", {**template, "occurrence_count": 4, "confidence": 0.7}, {**template, **learnt})
    rule = audit_event("categorization_templates", "UPDATE", template, {**template, "debit_account": "6212"})
    assert has(rule, code="categorization_template.updated", object="Spotify AB", details=["Debetkonto: 6540 → 6212"])

  def test_the_statutory_payroll_constants(self) -> None:
    year = {"config_year": 2026, "employer_fee_rate": 0.3142, "created_at": "x"}
    updated = audit_event("salary_payroll_config", "UPDATE", year, {**year, "employer_fee_rate": 0.3097, "created_at": "y"}, user_id=None, actor_type="system")
    assert has(updated, category="installningar", code="payroll_config.updated", object="Löneår 2026")
    assert updated["details"] == ["employer_fee_rate: 0.3142 → 0.3097"]
    assert updated["actor"]["type"] == "system"

  def test_import_logs_add_only_a_deletion(self) -> None:
    assert silent("sie_imports", "INSERT", None, {"filename": "bok.se"})
    deleted = audit_event("sie_imports", "DELETE", {"filename": "bok.se"})
    assert has(deleted, category="import", code="sie_import.deleted", object="bok.se")
    assert silent("bank_file_imports", "UPDATE", None, {"filename": "kontoutdrag.csv"})
    assert audit_event("bank_file_imports", "DELETE", {"filename": "kontoutdrag.csv"})["code"] == "bank_file_import.deleted"


class TestGrants:
  GRANT = {
    "id": "g-1",
    "counterparty_key": "spotify",
    "counterparty_label": "Spotify AB",
    "version": 1,
    "account_number": "5420",
    "vat_treatment": "standard_25",
    "line_accounts": ["1930", "2641", "5420"],
    "amount_limit_sek": 5000,
    "monthly_limit_sek": 10000,
    "credential_scope": "any",
    "valid_from": "2026-10-12T08:00:00Z",
    "revoked_at": None,
    "revoked_reason": None,
  }
  SUPPLIER = {
    **GRANT,
    "operation_type": "create_supplier_invoice_from_inbox",
    "counterparty_key": "supplier:s-1",
    "counterparty_label": "Telia Sverige AB",
    "supplier_id": "s-1",
    "account_number": None,
    "item_lines": ["3740:0", "6212:25"],
    "reverse_charge_kind": None,
    "line_accounts": ["2440", "2641", "3740", "6212"],
    "amount_limit_sek": 1500,
    "monthly_limit_sek": None,
    "valid_from": "2026-10-17T08:00:00Z",
  }
  SUPPLIER_OBJECT = f"Regel för automatisk bokföring av leverantörsfakturor: Telia Sverige AB, upp till 1{NBSP}500 kr inklusive moms"

  @staticmethod
  def revoked(grant: dict[str, Any], reason: str) -> Any:
    return audit_event("company_grants", "UPDATE", grant, {**grant, "revoked_at": "2026-10-20T08:00:00Z", "revoked_reason": reason})

  def test_dates_the_rule_when_accepted_saying_what_it_permits(self) -> None:
    assert has(
      audit_event("company_grants", "INSERT", None, self.GRANT, actor_type="api_key", actor_label="Claude"),
      category="installningar",
      code="grant.accepted",
      event="Regel för automatisk bokföring godkänd",
      object=f"Regel för automatisk bokföring: Spotify AB, upp till 5{NBSP}000 kr",
      details=[
        "Version: 1",
        "Bokföring: konto 5420, moms 25 %",
        "Konton i verifikatet: 1930, 2641, 5420",
        f"Högst per månad: 10{NBSP}000 kr",
        "Gäller: alla nycklar i företaget",
        "Gäller från: 2026-10-12",
      ],
    )

  def test_dates_a_revocation_and_a_supersession_and_nothing_else(self) -> None:
    revoked = self.revoked(self.GRANT, "revoked")
    assert has(revoked, code="grant.revoked", event="Regel för automatisk bokföring återkallad", details=["Version: 1"])
    superseded = self.revoked(self.GRANT, "superseded")
    assert has(superseded, code="grant.superseded", event="Regel för automatisk bokföring ersatt av ny version")
    assert silent("company_grants", "UPDATE", self.GRANT, self.GRANT)

  def test_dates_a_suppliers_rule_with_its_line_bookings_and_vat(self) -> None:
    event = audit_event("company_grants", "INSERT", None, self.SUPPLIER)
    assert has(event, code="grant.accepted", event="Regel för automatisk bokföring godkänd", object=self.SUPPLIER_OBJECT)
    assert event["details"] == [
      "Version: 1",
      "Leverantör: Telia Sverige AB (s-1)",
      "Fakturarader: konto 3740 utan moms, konto 6212 moms 25 %",
      "Momsbehandling: moms 25 %",
      "Gäller: fakturor från inkorgen i SEK med underlag, som bokförs när de registreras",
      "Konton i verifikatet: 2440, 2641, 3740, 6212",
      "Gäller: alla nycklar i företaget",
      "Gäller från: 2026-10-17",
    ]
    abroad = {**self.SUPPLIER, "item_lines": ["6540:0"], "vat_treatment": "reverse_charge", "reverse_charge_kind": "eu_services"}
    details = audit_event("company_grants", "INSERT", None, abroad)["details"]
    assert "Momsbehandling: omvänd betalningsskyldighet (tjänster från EU)" in details
    assert has(self.revoked(self.SUPPLIER, "revoked"), code="grant.revoked", object=self.SUPPLIER_OBJECT)

  def test_dates_the_pause_and_the_resumption_of_every_rule(self) -> None:
    paused = audit_event("company_grant_settings", "INSERT", None, {"paused": True})
    assert has(paused, code="grants.paused", event="Automatisk bokföring enligt regler pausad", object="Alla regler för automatisk bokföring")
    assert audit_event("company_grant_settings", "UPDATE", {"paused": True}, {"paused": False})["code"] == "grants.resumed"
    assert silent("company_grant_settings", "UPDATE", {"paused": True}, {"paused": True})


class TestAttest:
  POLICY = {
    "company_id": "company-1",
    "enabled": True,
    "threshold_amount": 5000,
    "mode": "any",
    "attesters": ["user-anna"],
    "preparer_may_attest": False,
    "updated_by": "user-1",
  }
  LEVELS = {**POLICY, "threshold_amount": None, "attesters": ["a", "b"], "two_step_from_sek": None}
  FORATTEST = {**LEVELS, "pre_attesters": [], "project_attesters": {}}

  def test_states_every_rule_when_the_policy_is_first_saved(self) -> None:
    assert has(
      audit_event("company_attest_policies", "INSERT", None, self.POLICY),
      category="installningar",
      code="attest_policy.created",
      event="Attestregler för leverantörsfakturor sparade",
      object="Leverantörsfakturor",
      details=[
        "Attest krävs: Ja",
        f"Från belopp: 5{NBSP}000 kr",
        "Attest av: en attestant räcker",
        "Attestanter: 1 st",
        "Den som registrerat får attestera: Nej",
      ],
    )

  def test_lists_only_the_rules_a_change_touched_an_attester_swapped_included(self) -> None:
    changed = {**self.POLICY, "threshold_amount": None, "mode": "all", "attesters": ["user-bo"]}
    event = audit_event("company_attest_policies", "UPDATE", self.POLICY, changed)
    assert has(event, code="attest_policy.updated", event="Attestregler för leverantörsfakturor ändrade")
    assert event["details"] == [
      f"Från belopp: 5{NBSP}000 kr → alla fakturor",
      "Attest av: en attestant räcker → alla attestanter",
      "Attestanter: 1 st → 1 st",
    ]

  def test_renders_nothing_for_an_update_that_changed_no_rule(self) -> None:
    assert silent("company_attest_policies", "UPDATE", self.POLICY, {**self.POLICY, "updated_by": "user-2"})

  def test_states_a_limit_set_changed_and_removed(self) -> None:
    limit = {"user_id": "user-anna", "scope": "supplier_invoice", "max_amount_sek": 50000, "updated_by": "user-1"}
    amount = f"50{NBSP}000 kr"
    assert has(
      audit_event("company_attest_limits", "INSERT", None, limit),
      category="installningar",
      code="attest_limit.set",
      event="Attestgräns satt för leverantörsfakturor",
      object="Leverantörsfakturor",
      details=[f"Gräns: {amount}"],
    )
    changed = audit_event("company_attest_limits", "UPDATE", limit, {**limit, "max_amount_sek": None})
    assert has(changed, code="attest_limit.changed", details=[f"Gräns: {amount} → ingen gräns"])
    removed = audit_event("company_attest_limits", "DELETE", limit)
    assert has(removed, code="attest_limit.removed", event="Attestgräns borttagen för leverantörsfakturor", details=[f"Gräns: {amount}"])
    assert silent("company_attest_limits", "UPDATE", limit, {**limit, "updated_by": "user-2"})

  def test_names_two_attesters_from_an_amount_among_the_policy_rules(self) -> None:
    event = audit_event("company_attest_policies", "UPDATE", self.LEVELS, {**self.LEVELS, "two_step_from_sek": 100000})
    assert has(event, code="attest_policy.updated", details=[f"Två attestanter från: aldrig → 100{NBSP}000 kr"])

  def test_states_no_forattest_when_the_policy_names_none_and_the_change_when_it_does(self) -> None:
    created = audit_event("company_attest_policies", "INSERT", None, self.FORATTEST)
    assert not any(detail.startswith("Förattest") for detail in created["details"])
    named = {**self.FORATTEST, "pre_attesters": ["c"], "project_attesters": {"P100": ["d"], "P200": ["d", "e"]}}
    updated = audit_event("company_attest_policies", "UPDATE", self.FORATTEST, named)
    assert updated["details"] == ["Förattest av fakturor utan projekt: 0 st → 1 st", "Förattest per projekt: 0 projekt → 2 projekt"]

  def test_states_a_substitute_added_and_removed_with_its_period(self) -> None:
    row = {"user_id": "a", "substitute_user_id": "b", "starts_on": "2026-12-21", "ends_on": "2027-01-06"}
    period = ["Period: 2026-12-21 till 2027-01-06"]
    added = audit_event("company_attest_substitutes", "INSERT", None, row)
    assert has(added, category="installningar", code="attest_substitute.added", event="Ersättare för attest vald", object="Leverantörsfakturor")
    assert added["details"] == period
    assert has(audit_event("company_attest_substitutes", "DELETE", row), code="attest_substitute.removed", details=period)


class TestHardBlocks:
  BLOCK = {
    "id": "block-1",
    "version": 1,
    "accounts": ["6250", "5410"],
    "counterparty_key": "google cloud",
    "counterparty_label": "Google Cloud",
    "amount_from_sek": "5000.00",
    "vat_treatment": "reverse_charge",
    "note": "Kontrollanten granskar",
    "valid_from": "2026-10-29T10:00:00Z",
    "revoked_at": None,
    "revoked_reason": None,
  }

  def test_is_an_audited_table(self) -> None:
    assert "booking_review_rules" in AUDITED_TABLES

  def test_states_what_a_block_matches_when_it_is_added(self) -> None:
    assert has(
      audit_event("booking_review_rules", "INSERT", None, self.BLOCK),
      category="installningar",
      code="booking_review_rule.created",
      event="Spärr för bokföring tillagd",
      object=f"Spärr: konton 6250, 5410, Google Cloud, från 5{NBSP}000 kr, omvänd betalningsskyldighet",
      details=[
        "Version: 1",
        "Gäller: bokningar av bankrader som spärren träffar bokförs bara av en person, från granskningen",
        "Anteckning: Kontrollanten granskar",
        "Gäller från: 2026-10-29",
      ],
    )

  def test_states_an_archive_and_a_new_version_and_nothing_else(self) -> None:
    def revoked(reason: str) -> Any:
      new = {**self.BLOCK, "revoked_at": "2026-10-30T09:00:00Z", "revoked_reason": reason}
      return audit_event("booking_review_rules", "UPDATE", self.BLOCK, new)

    assert has(revoked("archived"), code="booking_review_rule.archived", event="Spärr för bokföring arkiverad", details=["Version: 1"])
    assert revoked("superseded")["code"] == "booking_review_rule.superseded"
    assert silent("booking_review_rules", "UPDATE", self.BLOCK, {**self.BLOCK})

  def test_names_a_block_on_one_account_and_no_vat_in_the_singular(self) -> None:
    single = {**self.BLOCK, "accounts": ["6071"], "counterparty_key": None, "counterparty_label": None, "amount_from_sek": None}
    event = audit_event("booking_review_rules", "INSERT", None, {**single, "vat_treatment": "none"})
    assert event["object"] == "Spärr: konto 6071, utan moms"


class TestEmployeePayBasis:
  # What audit_employee_pay_basis writes: the pay-basis columns and the name.
  BASIS: dict[str, Any] = {
    **dict.fromkeys(EMPLOYEE_PAY_FIELDS),
    "first_name": "Test",
    "last_name": "Testsson",
    "employment_type": "employee",
    "personnel_category": "tjansteman",
    "employment_start": "2026-01-01",
    "employment_degree": 100,
    "hours_per_week": 40,
    "workdays_per_week": 5,
    "salary_type": "monthly",
    "monthly_salary": 30000,
    "tax_table_number": 33,
    "tax_column": 1,
    "is_sidoinkomst": False,
    "f_skatt_status": "a_skatt",
    "vacation_rule": "procentregeln",
    "vacation_days_per_year": 25,
    "vacation_days_saved": 0,
    "semestertillagg_rate": 0.0043,
    "vaxa_stod_eligible": False,
    "default_dimensions": {},
    "is_active": True,
  }

  def test_is_an_audited_table(self) -> None:
    assert "employees" in AUDITED_TABLES

  @pytest.mark.asyncio
  async def test_labels_exactly_the_columns_the_trigger_logs_and_nothing_that_identifies_the_person(self, session: AsyncSession) -> None:
    source = (await session.execute(text("SELECT pg_get_functiondef('public.audit_employee_pay_basis()'::regprocedure)"))).scalar_one()
    match = re.search(r"c_pay_keys CONSTANT text\[\] := ARRAY\[([^\]]*)\]", source)
    assert match is not None
    logged = re.findall(r"'([^']+)'", match[1])
    assert list(EMPLOYEE_PAY_FIELDS) == logged
    contact = {"email", "phone", "address_line1", "postal_code", "city", "tax_municipality"}
    assert not (contact | {"personnummer", "personnummer_last4", "clearing_number", "bank_account_number"}) & set(logged)

  def test_states_the_starting_pay_basis_without_unset_fields_or_a_no(self) -> None:
    assert has(
      audit_event("employees", "INSERT", None, self.BASIS),
      category="installningar",
      code="employee.created",
      event="Anställd upplagd med lönegrunder",
      object="Test Testsson",
      details=[
        "Anställningstyp: Anställd",
        "Personalkategori: Tjänsteman",
        "Anställningsdatum: 2026-01-01",
        "Sysselsättningsgrad (%): 100",
        "Timmar per vecka: 40",
        "Arbetsdagar per vecka: 5",
        "Löneform: Månadslön",
        "Månadslön: 30000",
        "Skattetabell: 33",
        "Skattekolumn: 1",
        "Skatteform: A-skatt",
        "Semesterregel: Procentregeln",
        "Semesterdagar per år: 25",
        "Sparade semesterdagar: 0",
        "Semestertillägg, procentsats: 0.0043",
        "Aktiv: Ja",
      ],
    )

  def test_states_each_changed_field_old_and_new(self) -> None:
    raised = {**self.BASIS, "monthly_salary": 32500, "employment_degree": 80, "vacation_rule": "sammaloneregeln"}
    event = audit_event("employees", "UPDATE", self.BASIS, raised)
    assert has(event, category="installningar", code="employee.pay_basis_updated", event="Lönegrunder ändrade", object="Test Testsson")
    assert event["details"] == [
      "Sysselsättningsgrad (%): 100 → 80",
      "Månadslön: 30000 → 32500",
      "Semesterregel: Procentregeln → Sammalöneregeln",
    ]

  def test_a_soft_delete_reads_as_the_employee_turned_inactive(self) -> None:
    assert audit_event("employees", "UPDATE", self.BASIS, {**self.BASIS, "is_active": False})["details"] == ["Aktiv: Ja → Nej"]

  def test_renders_nothing_for_a_name_change_and_never_a_column_outside_the_pay_basis(self) -> None:
    assert silent("employees", "UPDATE", self.BASIS, {**self.BASIS, "last_name": "Annan"})
    old = {**self.BASIS, "personnummer": "old-ciphertext", "bank_account_number": "1111"}
    new = {**self.BASIS, "personnummer": "new-ciphertext", "bank_account_number": "2222", "hourly_rate": 250}
    leaked = audit_event("employees", "UPDATE", old, new)
    assert leaked["details"] == ["Timlön: (tomt) → 250"]
    assert not re.search("ciphertext|1111|2222", str(leaked))


def linked(id_: str, series: str, number: int, source_type: str, source_id: str | None = None) -> tuple[str, dict[str, Any]]:
  return id_, {"id": id_, "voucher_series": series, "voucher_number": number, "source_type": source_type, "source_id": source_id}


class TestBankAnchorMoves:
  TX = {
    "id": "tx-1",
    "date": "2026-03-10",
    "description": "Kortköp Kontorsvaror",
    "amount": -700,
    "currency": "SEK",
    "journal_entry_id": "entry-1",
    "is_business": True,
  }
  LINK = {"id": "link-1", "transaction_id": "tx-1", "journal_entry_id": "entry-1", "allocated_amount": -700, "role": "bank_line"}
  CTX = NormaliseContext(linked_entry_by_id=dict([linked("entry-1", "A", 12, "bank_transaction", "tx-1"), linked("entry-2", "A", 14, "manual")]))

  def test_both_anchors_are_audited_tables(self) -> None:
    assert {"transactions", "transaction_voucher_links"} <= set(AUDITED_TABLES)

  def test_a_correction_moving_the_bank_row_names_the_row_and_both_verifikat(self) -> None:
    assert has(
      audit_event("transactions", "UPDATE", self.TX, {**self.TX, "journal_entry_id": "entry-2"}, ctx=self.CTX),
      category="verifikation",
      code="bank_transaction.moved",
      event="Bankhändelse flyttad till annat verifikat",
      object="2026-03-10 Kortköp Kontorsvaror",
      details=["Verifikat: A12 → A14", "Belopp: −700,00 SEK"],
      actor=USER_ACTOR,
    )

  def test_a_storno_releasing_the_bank_row_names_the_verifikat_it_left(self) -> None:
    assert has(
      audit_event("transactions", "UPDATE", self.TX, {**self.TX, "journal_entry_id": None, "is_business": None}, ctx=self.CTX),
      code="bank_transaction.released",
      event="Bankhändelsens koppling till verifikat borttagen",
      details=["Verifikat: A12", "Belopp: −700,00 SEK"],
    )

  def test_a_moved_and_a_removed_link_carry_the_bank_row_the_role_and_the_amount(self) -> None:
    assert has(
      audit_event("transaction_voucher_links", "UPDATE", self.LINK, {**self.LINK, "journal_entry_id": "entry-2"}, ctx=self.CTX),
      category="verifikation",
      code="bank_link.moved",
      event="Bankkoppling flyttad till annat verifikat",
      details=["Verifikat: A12 → A14", "Bankhändelse: tx-1", "Roll: bankrad", "Belopp: −700,00"],
    )
    assert has(
      audit_event("transaction_voucher_links", "DELETE", {**self.LINK, "role": "clearing"}, ctx=self.CTX),
      code="bank_link.released",
      event="Bankkoppling borttagen",
      details=["Verifikat: A12", "Bankhändelse: tx-1", "Roll: clearing", "Belopp: −700,00"],
    )

  def test_renders_nothing_for_a_first_booking_an_insert_or_a_bank_row_delete(self) -> None:
    assert silent("transactions", "UPDATE", {**self.TX, "journal_entry_id": None}, self.TX)
    assert silent("transaction_voucher_links", "INSERT", None, self.LINK)
    assert silent("transactions", "DELETE", self.TX)


class TestSkattekontoLinks:
  ROW: dict[str, Any] = {
    "id": "skv-1",
    "transaktionsdatum": "2026-03-12",
    "transaktionstext": "Debiterad preliminärskatt",
    "belopp_skatteverket": -12345.5,
    "status": "booked",
    "journal_entry_id": None,
    "suggested_journal_entry_id": "entry-9",
    "is_ignored": False,
  }
  LINKED = {**ROW, "journal_entry_id": "entry-9", "suggested_journal_entry_id": None}
  AMOUNT = f"Belopp: −12{NBSP}345,50 kr"
  CTX = NormaliseContext(linked_entry_by_id=dict([linked("entry-9", "A", 214, "import"), linked("entry-10", "S", 3, "system", "skv-1")]))

  def changed(self, old: dict[str, Any], new: dict[str, Any], *, ctx: NormaliseContext | None = CTX) -> Any:
    return audit_event("skattekonto_transactions", "UPDATE", old, new, ctx=ctx, record_id="skv-1")

  def test_is_an_audited_table(self) -> None:
    assert "skattekonto_transactions" in AUDITED_TABLES

  def test_a_link_names_the_event_its_amount_and_the_verifikat_as_a_decision(self) -> None:
    assert has(
      self.changed(self.ROW, self.LINKED),
      category="beslut",
      code="skattekonto.linked",
      event="Skattekontohändelse kopplad till verifikat",
      object="2026-03-12 Debiterad preliminärskatt",
      details=[self.AMOUNT, "Verifikat: A214"],
      actor=USER_ACTOR,
    )

  def test_a_link_to_the_verifikat_bokfor_created_for_the_row_reads_as_booked(self) -> None:
    event = self.changed(self.ROW, {**self.ROW, "journal_entry_id": "entry-10"})
    assert has(event, code="skattekonto.booked", event="Skattekontohändelse bokförd", details=[self.AMOUNT, "Verifikat: S3"])

  def test_an_unlink_names_the_verifikat_it_left_and_a_deleted_draft_as_removed(self) -> None:
    event = self.changed(self.LINKED, self.ROW)
    assert has(event, code="skattekonto.unlinked", event="Skattekontohändelsens koppling borttagen", details=[self.AMOUNT, "Verifikat: A214"])
    gone = {**self.ROW, "journal_entry_id": "entry-deleted"}
    assert self.changed(gone, self.ROW)["details"] == [self.AMOUNT, "Verifikat: borttaget"]
    # Without a lookup the report does not guess.
    assert self.changed(gone, self.ROW, ctx=None)["details"] == [self.AMOUNT, "Verifikat: okänt"]

  def test_a_link_moved_from_one_verifikat_to_another_names_both(self) -> None:
    event = self.changed(self.LINKED, {**self.LINKED, "journal_entry_id": "entry-10"})
    assert has(event, code="skattekonto.relinked", details=[self.AMOUNT, "Verifikat: A214 → S3"])

  def test_ignoring_and_restoring_a_row(self) -> None:
    ignored = {**self.ROW, "is_ignored": True, "suggested_journal_entry_id": None}
    event = self.changed(self.ROW, ignored)
    assert has(event, category="beslut", code="skattekonto.ignored", event="Skattekontohändelse ignorerad", details=[self.AMOUNT])
    assert has(self.changed(ignored, self.ROW), code="skattekonto.restored", event="Ignorerad skattekontohändelse återställd")

  def test_renders_nothing_for_a_change_that_is_neither_nor_for_insert_or_delete(self) -> None:
    assert silent("skattekonto_transactions", "UPDATE", self.ROW, {**self.ROW, "suggested_journal_entry_id": None, "status": "upcoming"})
    assert silent("skattekonto_transactions", "INSERT", None, self.LINKED)
    assert silent("skattekonto_transactions", "DELETE", self.LINKED)

  def test_collapses_a_burst_of_ignores_by_one_person_into_one_row(self) -> None:
    ignores = []
    for i in range(12):
      row = {**self.ROW, "transaktionstext": f"Händelse {i}"}
      audited = audit_row("skattekonto_transactions", "UPDATE", row, {**row, "is_ignored": True}, id=f"ign-{i}", created_at=f"2026-03-10T10:00:{i:02d}.000Z")
      event = audit_row_to_event(audited, self.CTX)
      assert event is not None
      ignores.append(event)
    [out] = collapse_bursts(sort_events(ignores))
    assert has(out, code="skattekonto.ignored.bulk", event="Skattekontohändelser ignorerade", object="12 händelser", category="beslut", count=12)


class TestContractRevenue:
  SETTINGS = {"id": "crs-1", "method": "successiv", "revenue_account": "3095", "updated_at": "2026-03-10T09:00:00.000Z"}
  TERMS = ["Metod: Successiv vinstavräkning", "Konto för upparbetade intäkter: 3095"]

  def test_is_an_audited_table(self) -> None:
    assert "contract_revenue_settings" in AUDITED_TABLES

  def test_states_the_method_and_account_when_chosen(self) -> None:
    assert has(
      audit_event("contract_revenue_settings", "INSERT", None, self.SETTINGS),
      category="installningar",
      code="contract_revenue_settings.created",
      event="Metod och konto för pågående arbeten valda",
      object="Pågående arbeten",
      details=self.TERMS,
    )

  def test_shows_a_change_of_method_or_account_and_nothing_for_a_save_that_changed_neither(self) -> None:
    changed = {**self.SETTINGS, "method": "fardigstallande", "revenue_account": "3096"}
    event = audit_event("contract_revenue_settings", "UPDATE", self.SETTINGS, changed)
    assert event["code"] == "contract_revenue_settings.updated"
    assert event["details"] == [
      "Metod: Successiv vinstavräkning → Färdigställandemetoden",
      "Konto för upparbetade intäkter: 3095 → 3096",
    ]
    assert silent("contract_revenue_settings", "UPDATE", self.SETTINGS, {**self.SETTINGS, "updated_at": "2026-03-11T09:00:00.000Z"})

  def test_states_what_was_removed(self) -> None:
    event = audit_event("contract_revenue_settings", "DELETE", self.SETTINGS)
    assert has(event, code="contract_revenue_settings.deleted", event="Pågående arbeten används inte längre", details=self.TERMS)
