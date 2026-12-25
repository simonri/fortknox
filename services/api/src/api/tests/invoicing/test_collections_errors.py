"""Port of src/lib/collections/__tests__/errors.test.ts."""

import pytest
from api.common.structured_errors import get_error_entry
from api.invoices.collections_errors import (
  COLLECTIONS_ERROR_MESSAGES,
  PROVIDER_FALLBACK_NAME,
  CollectionsError,
  collections_envelope_code,
  collections_error_message,
  provider_display_name,
)
from api.mcp.service import ConnectorCallError

# @accounted/connect-contract's CONNECTOR_ERROR_CODES, the ones a collections or delivery call can answer.
CONTRACT_CODES = (
  "CONNECTOR_COLLECTIONS_ACTION_UNAVAILABLE",
  "CONNECTOR_COLLECTIONS_AMOUNT_INVALID",
  "CONNECTOR_COLLECTIONS_CASE_NOT_OWNED",
  "CONNECTOR_COLLECTIONS_DEBTOR_INVALID",
  "CONNECTOR_COLLECTIONS_DUPLICATE_CASE",
  "CONNECTOR_COLLECTIONS_NOT_APPROVED",
  "CONNECTOR_COLLECTIONS_NOT_ONBOARDED",
  "CONNECTOR_DELIVERY_DOCUMENT_REJECTED",
  "CONNECTOR_DELIVERY_METHOD_UNAVAILABLE",
  "CONNECTOR_IDEMPOTENCY_IN_FLIGHT",
  "CONNECTOR_IDEMPOTENCY_MISMATCH",
  "CONNECTOR_UPSTREAM_DISABLED",
  "CONNECTOR_CONNECTION_NOT_OWNED",
  "CONNECTOR_CONTRACT_VERSION_UNSUPPORTED",
)


class TestCollectionsErrorWords:
  def test_fills_in_the_provider_or_the_neutral_word_with_a_capital_at_the_start_of_a_sentence(self) -> None:
    named = collections_error_message("CONNECTOR_UNREACHABLE", provider="Acme Inkasso")
    assert named == "Kunde inte nå Acme Inkasso just nu. Försök igen om en stund."
    refused = "CONNECTOR_COLLECTIONS_DEBTOR_INVALID"
    assert collections_error_message(refused) == (
      "Inkassobolaget godtog inte kunduppgifterna. Kontrollera adress och person- eller organisationsnummer."
    )
    assert collections_error_message(refused, locale="en").startswith("The collection agency did not accept")

  @pytest.mark.parametrize(
    ("code", "envelope"),
    [
      ("CONNECTOR_UNREACHABLE", "COLLECTIONS_CONNECTOR_UNREACHABLE"),
      ("CONNECTOR_PROTOCOL_ERROR", "COLLECTIONS_CONNECTOR_PROTOCOL_ERROR"),
      ("CONNECTOR_SCOPE_MISSING", "COLLECTIONS_CONNECTOR_SCOPE_MISSING"),
      ("HTTP_500", "COLLECTIONS_CONNECTOR_ERROR"),
      ("CONNECTOR_UPSTREAM_ERROR", "COLLECTIONS_CONNECTOR_ERROR"),
      ("CONNECTOR_COLLECTIONS_DUPLICATE_CASE", "CONNECTOR_COLLECTIONS_DUPLICATE_CASE"),
    ],
  )
  def test_answers_peppol_worded_and_unknown_codes_under_their_own_collections_codes(self, code: str, envelope: str) -> None:
    assert collections_envelope_code(code) == envelope

  def test_has_words_for_every_collections_and_delivery_code_of_the_contract(self) -> None:
    assert [code for code in CONTRACT_CODES if code not in COLLECTIONS_ERROR_MESSAGES] == []

  @pytest.mark.parametrize("code", COLLECTIONS_ERROR_MESSAGES)
  def test_registers_every_envelope_code_with_the_neutral_fallback_equal_to_the_template(self, code: str) -> None:
    entry = get_error_entry(code)
    assert entry is not None
    assert (entry.message_sv, entry.message_en) == (collections_error_message(code), collections_error_message(code, locale="en"))
    # A message that names the provider is composed at throw time.
    assert entry.thrown_message_sv is ("{provider}" in COLLECTIONS_ERROR_MESSAGES[code][0])

  def test_picks_the_provider_name_from_the_catalogue_then_the_connection_row_then_the_neutral_word(self) -> None:
    assert provider_display_name(catalogue_name="A", connection_name="B") == "A"
    assert provider_display_name(catalogue_name=" ", connection_name="B") == "B"
    assert provider_display_name() == PROVIDER_FALLBACK_NAME["sv"]
    assert provider_display_name(locale="en") == PROVIDER_FALLBACK_NAME["en"]

  def test_wraps_a_connector_failure_without_losing_its_fields(self) -> None:
    wrapped = CollectionsError.from_connector(ConnectorCallError("x", code="HTTP_503", retryable=True, detail="d", status=503))
    assert isinstance(wrapped, CollectionsError)
    assert (str(wrapped), wrapped.code, wrapped.retryable, wrapped.detail, wrapped.status) == ("x", "HTTP_503", True, "d", 503)
    assert CollectionsError.from_connector(wrapped) is wrapped
