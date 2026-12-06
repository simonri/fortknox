"""Port of src/lib/api/__tests__/schemas.test.ts, part 5: UpdateSettingsSchema."""

import pytest
from api.bookkeeping.service import standard_voucher_series_map
from api.common.api_schemas.settings import UpdateSettingsSchema
from api.tests.platform.api_schemas_helpers import data, find, issues, ok, parse
from api.tests.port_manifest import behind_pin

S = UpdateSettingsSchema
VAT_NUMBER_STUB = "api.vat.service.normalize_vat_number"


class TestUpdateSettingsSchema:
  def test_accepts_empty_update(self) -> None:
    assert ok(S, {})

  def test_accepts_partial_update(self) -> None:
    assert ok(S, {"company_name": "My AB"})

  def test_rejects_more_than_19_fixed_invoice_copy_recipients_in_total(self) -> None:
    raw = {
      "invoice_email_cc_addresses": [f"copy-{i}@example.test" for i in range(10)],
      "invoice_email_bcc_addresses": [f"archive-{i}@example.test" for i in range(10)],
    }
    assert not ok(S, raw)

  def test_accepts_empty_strings_when_clearing_nested_invoice_payment_account_fields(self) -> None:
    raw = {"invoice_payment_accounts": {"SEK": {"clearing_number": "", "account_number": "", "bankgiro": "", "plusgiro": "", "iban": "", "bic": ""}}}
    assert ok(S, raw)

  def test_accepts_a_usd_payment_account_with_routing_number_account_number_bic_and_no_iban(self) -> None:
    raw = {
      "invoice_payment_accounts": {
        "USD": {"bank_name": "Wise US Inc", "bic": "trwius35xxx", "bank_code": "084 009 519", "foreign_account_number": "9600 0012 3456 7890"}
      }
    }
    usd = data(S, raw)["invoice_payment_accounts"]["USD"]
    assert usd["bic"] == "TRWIUS35XXX"
    assert usd["bank_code"] == "084009519"
    assert usd["foreign_account_number"] == "9600001234567890"

  def test_accepts_a_gbp_payment_account_with_a_dashed_sort_code(self) -> None:
    assert ok(S, {"invoice_payment_accounts": {"GBP": {"bic": "NWBKGB2L", "bank_code": "60-16-13", "foreign_account_number": "31926819"}}})

  def test_rejects_a_usd_payment_account_with_neither_iban_nor_the_full_routing_triple(self) -> None:
    assert not ok(S, {"invoice_payment_accounts": {"USD": {"bank_code": "084009519", "foreign_account_number": "9600001234567890"}}})

  def test_still_requires_an_iban_for_an_eur_payment_account_even_with_a_routing_triple(self) -> None:
    assert not ok(S, {"invoice_payment_accounts": {"EUR": {"bic": "DEUTDEFF", "bank_code": "37040044", "foreign_account_number": "0532013000"}}})

  def test_accepts_null_when_clearing_the_legacy_sek_bank_account_mirror(self) -> None:
    raw = {
      "bank_name": None,
      "clearing_number": None,
      "account_number": None,
      "bankgiro": None,
      "plusgiro": None,
      "swish": None,
      "iban": None,
      "bic": None,
    }
    assert ok(S, raw)

  def test_accepts_and_normalizes_a_non_swedish_iban_in_the_legacy_sek_mirror(self) -> None:
    assert data(S, {"iban": "gb29 nwbk 6016 1331 9268 19"})["iban"] == "GB29NWBK60161331926819"

  def test_accepts_a_positive_next_arrival_number(self) -> None:
    # supplier-invoice start floor
    assert data(S, {"next_arrival_number": 248})["next_arrival_number"] == 248

  def test_rejects_a_non_positive_next_arrival_number(self) -> None:
    assert not ok(S, {"next_arrival_number": 0})
    assert not ok(S, {"next_arrival_number": -5})
    assert not ok(S, {"next_arrival_number": 1.5})

  @pytest.mark.needs_stub(VAT_NUMBER_STUB)
  def test_accepts_vat_registered_true_with_required_vat_number_and_moms_period(self) -> None:
    assert ok(S, {"vat_registered": True, "vat_number": "SE556123456701", "moms_period": "quarterly"})

  def test_accepts_vat_registered_true_without_vat_number_at_schema_level(self) -> None:
    # The route-level check uses the effective state.
    assert ok(S, {"vat_registered": True, "moms_period": "quarterly"})

  @pytest.mark.needs_stub(VAT_NUMBER_STUB)
  def test_accepts_vat_registered_true_without_moms_period_at_schema_level(self) -> None:
    assert ok(S, {"vat_registered": True, "vat_number": "SE556123456701"})

  @pytest.mark.needs_stub(VAT_NUMBER_STUB)
  def test_normalises_vat_number_to_the_canonical_se_12_form(self) -> None:
    # lowercase, spaces, hyphens
    assert data(S, {"vat_registered": True, "vat_number": "se 556123-4567 01", "moms_period": "quarterly"})["vat_number"] == "SE556123456701"

  @pytest.mark.needs_stub(VAT_NUMBER_STUB)
  def test_rejects_vat_number_with_14_digits(self) -> None:
    # The SE + 12-digit personnummer + 01 bug.
    vat_error = find(issues(S, {"vat_registered": True, "vat_number": "SE19900101123401", "moms_period": "quarterly"}), path_has="vat_number")
    assert vat_error is not None
    assert "SE följt av 12 siffror" in vat_error.message

  def test_allows_aktiebolag_with_kontantmetoden(self) -> None:
    # BFL 5 kap. 2 §
    assert ok(S, {"entity_type": "aktiebolag", "accounting_method": "cash"})

  def test_allows_aktiebolag_with_faktureringsmetoden(self) -> None:
    assert ok(S, {"entity_type": "aktiebolag", "accounting_method": "accrual"})

  def test_allows_enskild_firma_with_kontantmetoden(self) -> None:
    assert ok(S, {"entity_type": "enskild_firma", "accounting_method": "cash"})

  @pytest.mark.needs_stub(VAT_NUMBER_STUB)
  def test_accepts_full_update(self) -> None:
    raw = {
      "entity_type": "aktiebolag",
      "company_name": "Tech AB",
      "org_number": "556123-4567",
      "f_skatt": True,
      "vat_registered": True,
      "vat_number": "SE556123456701",
      "moms_period": "quarterly",
      "fiscal_year_start_month": 7,
      "accounting_method": "accrual",
      "invoice_default_days": 30,
    }
    assert ok(S, raw)

  def test_enforces_bfl_3_kap_enskild_firma_must_start_in_january(self) -> None:
    bfl_error = find(issues(S, {"entity_type": "enskild_firma", "fiscal_year_start_month": 7}), path_has="fiscal_year_start_month")
    assert bfl_error is not None
    assert "BFL" in bfl_error.message

  def test_allows_enskild_firma_with_january_start(self) -> None:
    assert ok(S, {"entity_type": "enskild_firma", "fiscal_year_start_month": 1})

  def test_allows_aktiebolag_with_any_start_month(self) -> None:
    for month in range(1, 13):
      assert ok(S, {"entity_type": "aktiebolag", "fiscal_year_start_month": month})

  def test_rejects_fiscal_year_start_month_out_of_range(self) -> None:
    assert not ok(S, {"fiscal_year_start_month": 0})
    assert not ok(S, {"fiscal_year_start_month": 13})

  def test_rejects_invalid_accounting_method(self) -> None:
    assert not ok(S, {"accounting_method": "hybrid"})

  def test_accepts_null_moms_period(self) -> None:
    # unregistered
    assert ok(S, {"moms_period": None})

  def test_validates_tax_deadline_filing_profile_fields(self) -> None:
    raw = {
      "vat_taxable_base_over_40m": True,
      "vat_has_eu_trade": True,
      "vat_filing_method": "electronic",
      "periodisk_sammanstallning_enabled": True,
      "periodisk_sammanstallning_filing_method": "paper",
    }
    assert ok(S, raw)
    assert not ok(S, {"vat_filing_method": "fax"})
    assert not ok(S, {"periodisk_sammanstallning_filing_method": "fax"})

  def test_rejects_invalid_email(self) -> None:
    assert not ok(S, {"email": "not-email"})

  def test_rejects_non_integer_invoice_default_days(self) -> None:
    assert not ok(S, {"invoice_default_days": 30.5})


class TestSwish:
  def test_accepts_a_swish_foretag_number(self) -> None:
    assert data(S, {"swish": "1234567890"})["swish"] == "1234567890"

  def test_accepts_a_swedish_mobile_number(self) -> None:
    assert data(S, {"swish": "0701234567"})["swish"] == "0701234567"

  def test_strips_whitespace_and_hyphens_before_validating(self) -> None:
    assert data(S, {"swish": "123 456 78 90"})["swish"] == "1234567890"

  def test_rejects_a_non_swish_foretag_non_mobile_number(self) -> None:
    assert not ok(S, {"swish": "0123456789"})

  def test_accepts_empty_string_for_clearing_the_value(self) -> None:
    assert ok(S, {"swish": ""})

  def test_accepts_invoice_show_swish_toggle(self) -> None:
    assert ok(S, {"invoice_show_swish": False})


class TestSendInvoiceReminders:
  def test_accepts_the_kill_switch_toggle(self) -> None:
    assert ok(S, {"send_invoice_reminders": False})


class TestReminderDayThresholds:
  def test_accepts_integer_thresholds_from_1_through_365(self) -> None:
    assert ok(S, {"reminder_days_level_1": 7, "reminder_days_level_2": 21, "reminder_days_level_3": 365})

  @pytest.mark.parametrize("days", [0, 366, 1.5])
  def test_rejects_invalid_threshold(self, days: float) -> None:
    assert not ok(S, {"reminder_days_level_1": days})


class TestInvoiceEmailTexts:
  def test_accepts_a_valid_nested_partial(self) -> None:
    assert data(S, {"invoice_email_texts": {"sv": {"body": "Tack för din beställning!"}}})["invoice_email_texts"] == {
      "sv": {"body": "Tack för din beställning!"}
    }

  def test_accepts_both_languages_with_all_four_fields(self) -> None:
    raw = {
      "invoice_email_texts": {
        "sv": {"subject": "Faktura {fakturanummer}", "greeting": "Hejsan,", "body": "Här kommer fakturan.", "signoff": "Allt gott,"},
        "en": {"subject": "Invoice {fakturanummer}", "greeting": "Hello,", "body": "Please find the invoice attached.", "signoff": "Best,"},
      }
    }
    assert ok(S, raw)

  def test_accepts_null_to_clear_all_overrides(self) -> None:
    assert data(S, {"invoice_email_texts": None})["invoice_email_texts"] is None

  def test_rejects_body_over_2000_characters(self) -> None:
    assert not ok(S, {"invoice_email_texts": {"sv": {"body": "x" * 2001}}})

  def test_rejects_subject_over_200_characters(self) -> None:
    assert not ok(S, {"invoice_email_texts": {"sv": {"subject": "x" * 201}}})

  def test_rejects_a_non_string_field_value(self) -> None:
    assert not ok(S, {"invoice_email_texts": {"sv": {"subject": 123}}})

  def test_strips_unknown_keys_inside_a_language_object(self) -> None:
    assert data(S, {"invoice_email_texts": {"sv": {"body": "Hej", "subjct": "typo"}}})["invoice_email_texts"] == {"sv": {"body": "Hej"}}

  def test_rejects_a_bare_string_as_the_column_value(self) -> None:
    assert not ok(S, {"invoice_email_texts": "Tack!"})


class TestReminderTextOverrides:
  def test_accepts_a_valid_nested_partial(self) -> None:
    assert data(S, {"reminder_text_overrides": {"level_2": {"body": "Betala nu, tack."}}})["reminder_text_overrides"] == {
      "level_2": {"body": "Betala nu, tack."}
    }

  def test_accepts_all_three_levels_with_subject_and_body(self) -> None:
    raw = {
      "reminder_text_overrides": {
        "level_1": {"subject": "Påminnelse: {fakturanummer}", "body": "Vänligen betala."},
        "level_2": {"subject": "Andra påminnelsen", "body": "Betala omgående."},
        "level_3": {"subject": "Inkassovarning", "body": "Sista påminnelsen innan inkasso."},
      }
    }
    assert ok(S, raw)

  def test_accepts_null_to_clear_all_overrides(self) -> None:
    assert data(S, {"reminder_text_overrides": None})["reminder_text_overrides"] is None

  def test_rejects_body_over_2000_characters(self) -> None:
    assert not ok(S, {"reminder_text_overrides": {"level_1": {"body": "x" * 2001}}})

  def test_rejects_subject_over_200_characters(self) -> None:
    assert not ok(S, {"reminder_text_overrides": {"level_1": {"subject": "x" * 201}}})

  def test_rejects_a_non_string_field_value(self) -> None:
    assert not ok(S, {"reminder_text_overrides": {"level_1": {"subject": 123}}})

  def test_strips_unknown_keys_inside_a_level_object(self) -> None:
    assert data(S, {"reminder_text_overrides": {"level_1": {"body": "Hej", "subjct": "typo"}}})["reminder_text_overrides"] == {"level_1": {"body": "Hej"}}

  def test_rejects_a_bare_string_as_the_column_value(self) -> None:
    assert not ok(S, {"reminder_text_overrides": "Betala!"})


class TestDefaultVoucherSeriesPerSourceType:
  def test_accepts_a_partial_map_that_omits_source_types(self) -> None:
    # Regression: Zod 4 enum-keyed z.record is exhaustive.
    assert ok(S, {"default_voucher_series_per_source_type": {"manual": "A", "bank_transaction": "C"}})

  def test_accepts_an_empty_map(self) -> None:
    assert ok(S, {"default_voucher_series_per_source_type": {}})

  def test_rejects_a_series_value_that_is_not_a_single_a_z_letter(self) -> None:
    assert not ok(S, {"default_voucher_series_per_source_type": {"manual": "ab"}})

  def test_rejects_an_unknown_source_type_key(self) -> None:
    assert not ok(S, {"default_voucher_series_per_source_type": {"not_a_source_type": "A"}})

  def test_accepts_the_full_standard_set(self) -> None:
    # The settings action sends every source type.
    standard = standard_voucher_series_map()
    assert data(S, {"default_voucher_series_per_source_type": dict(standard)})["default_voucher_series_per_source_type"] == standard


class TestVoucherSeriesLabels:
  def test_accepts_a_map_of_letters_to_names_and_trims_the_names(self) -> None:
    assert data(S, {"voucher_series_labels": {"L": "  Lön ", "N": "Utlägg"}})["voucher_series_labels"] == {"L": "Lön", "N": "Utlägg"}

  def test_strips_empty_names_so_a_cleared_field_removes_the_name(self) -> None:
    assert data(S, {"voucher_series_labels": {"L": "Lön", "K": "", "M": "   "}})["voucher_series_labels"] == {"L": "Lön"}

  def test_accepts_an_empty_map(self) -> None:
    assert data(S, {"voucher_series_labels": {}})["voucher_series_labels"] == {}

  def test_rejects_keys_that_are_not_a_single_uppercase_letter(self) -> None:
    assert not ok(S, {"voucher_series_labels": {"l": "Lön"}})
    assert not ok(S, {"voucher_series_labels": {"AB": "Lön"}})
    assert not ok(S, {"voucher_series_labels": {"": "Lön"}})

  def test_rejects_a_name_longer_than_40_characters(self) -> None:
    assert not ok(S, {"voucher_series_labels": {"L": "x" * 41}})

  def test_rejects_a_non_string_name(self) -> None:
    assert not ok(S, {"voucher_series_labels": {"L": 7}})


class TestSwedbankPaymentFileIds:
  """Swedbank's own ids for payment files (crm#1117, lib/payments/swedbank.ts)."""

  def test_accepts_both_ids_in_swedbank_format(self) -> None:
    parsed = data(S, {"swedbank_signer_id": "123456789ORI0001", "swedbank_corporate_pay_id": "123456789CPO0001"})
    assert (parsed["swedbank_signer_id"], parsed["swedbank_corporate_pay_id"]) == ("123456789ORI0001", "123456789CPO0001")

  def test_normalises_what_was_typed_spaces_hyphens_lower_case(self) -> None:
    parsed = data(S, {"swedbank_signer_id": "123456789-ori-0001", "swedbank_corporate_pay_id": " 123456789 cpo 0001 "})
    assert (parsed["swedbank_signer_id"], parsed["swedbank_corporate_pay_id"]) == ("123456789ORI0001", "123456789CPO0001")

  def test_clears_an_id_with_an_empty_string_or_null(self) -> None:
    parsed = data(S, {"swedbank_signer_id": "", "swedbank_corporate_pay_id": None})
    assert (parsed["swedbank_signer_id"], parsed["swedbank_corporate_pay_id"]) == (None, None)

  def test_refuses_an_org_number_a_swapped_id_or_a_short_id_naming_the_format(self) -> None:
    for field, value, format_ in [
      ("swedbank_signer_id", "5566778899", "123456789ORI0001"),
      ("swedbank_signer_id", "123456789CPO0001", "123456789ORI0001"),
      ("swedbank_corporate_pay_id", "123456789ORI0001", "123456789CPO0001"),
      ("swedbank_corporate_pay_id", "12345678CPO0001", "123456789CPO0001"),
    ]:
      assert format_ in issues(S, {field: value})[0].message, f"{field}={value}"

  # Swedbank gives a new company 06 + organisationsnummer + B001 (payments) and R001 (reporting) for its ISO 20022 1.0
  # file service and tells it to enter them in the business system (agent feedback seq 2321961). The files here
  # follow ISO 2.0, so the number is refused by name.
  def test_refuses_swedbanks_iso_1_0_agreement_number_by_name_in_both_fields_as_typed(self) -> None:
    for field in ["swedbank_signer_id", "swedbank_corporate_pay_id"]:
      for typed in ["065566778899B001", "06 556677-8899 b001", "065566778899R001"]:
        [issue] = issues(S, {field: typed})
        assert issue.path == [field]
        for part in ["avtalsnummer för ISO 20022 1.0", "Betala via banken behövs inget filavtal", "123456789ORI0001", "123456789CPO0001"]:
          assert part in issue.message, f"{field}={typed}: {part}"
        # Zod's custom issue carries `params: {en}`; ZodIssue.params holds the issue's other fields.
        assert "ISO 20022 1.0 agreement number" in issue.params.get("params", issue.params)["en"]

  def test_keeps_the_format_refusal_for_a_16_character_id_that_is_not_the_iso_1_0_shape(self) -> None:
    for typed in ["075566778899B001", "065566778899C001", "0655667788B001"]:
      assert issues(S, {"swedbank_signer_id": typed})[0].message == "SignerID ska ha formatet 123456789ORI0001 (9 siffror, ORI, 4 siffror)"

  @behind_pin("files", "src/lib/errors/refusal.ts", "fieldIssue reads an issue's params.en for message_en")
  def test_answers_the_iso_1_0_refusal_to_an_agent_in_english_and_swedish(self) -> None:
    from api.common.errors import get_structured_error

    error = get_structured_error(parse(S, {"swedbank_signer_id": "065566778899B001"}).error)
    assert error.code == "VALIDATION_ERROR"
    assert "swedbank_signer_id: This is Swedbank's ISO 20022 1.0 agreement number" in str(error.message_en)
    assert "Pay through the bank needs no file agreement" in str(error.message_en)
    assert "Det här är Swedbanks avtalsnummer för ISO 20022 1.0" in str(error.message_sv)


class TestNordeaSignerId:
  """Nordea's Signer ID for payment files (crm#1530, lib/payments/nordea.ts)."""

  def test_stores_what_was_typed_normalised_spaces_hyphens_lower_case(self) -> None:
    for typed in ["NB10000123456", "nb 1000 0123 456", "NB-10000-123456"]:
      assert data(S, {"nordea_signer_id": typed})["nordea_signer_id"] == "NB10000123456", typed

  def test_clears_it_with_an_empty_string_or_null(self) -> None:
    for value in ["", "  ", None]:
      assert data(S, {"nordea_signer_id": value})["nordea_signer_id"] is None

  def test_refuses_other_characters_and_more_than_35_naming_the_rule(self) -> None:
    for value in ["NB1000/0123", "Å1234", "N" * 36]:
      assert "bokstäver och siffror" in issues(S, {"nordea_signer_id": value})[0].message, value
