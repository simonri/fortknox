"""src/lib/documents/__tests__/model-reading.test.ts: the model's own reading of a document, kept apart from a
person's correction (api.documents.model_reading)."""

from api.documents.model_reading import is_model_extraction, model_reading_of, model_reading_to_keep

MODEL = {"supplier": {"name": "Telia"}, "totals": {"total": 500}}
PERSON = {"supplier": {"name": "Telia Sverige AB"}, "totals": {"total": 500}}
T1 = "2026-10-01T08:00:00.000Z"
T2 = "2026-10-02T08:00:00.000Z"
FRESH = {"supplier": {"name": "Telia AB"}}


class TestIsModelExtraction:
  def test_takes_a_model_id_and_refuses_the_skip_and_failure_stamps(self) -> None:
    assert is_model_extraction("claude-sonnet") is True
    assert is_model_extraction("invoice-inbox") is True
    assert is_model_extraction("skipped:no_ai_entitlement") is False
    assert is_model_extraction("failed:no_raw_text") is False
    assert is_model_extraction("") is False
    assert is_model_extraction(None) is False


class TestModelReadingToKeep:
  def test_keeps_the_rows_reading_when_a_model_wrote_it_and_nothing_is_kept_yet(self) -> None:
    row = {"extracted_data": MODEL, "extraction_model": "claude-sonnet", "extracted_at": T1, "model_reading": None}
    assert model_reading_to_keep(row) == {"extracted_data": MODEL, "extraction_model": "claude-sonnet", "extracted_at": T1}

  def test_leaves_a_kept_copy_that_belongs_to_the_current_extraction_alone(self) -> None:
    row = {
      "extracted_data": PERSON,
      "extraction_model": "claude-sonnet",
      "extracted_at": T1,
      "model_reading": {"extracted_data": MODEL, "extraction_model": "claude-sonnet", "extracted_at": T1},
    }
    assert model_reading_to_keep(row) is None

  def test_replaces_a_stale_copy_a_new_extraction_wrote_the_row_since(self) -> None:
    row = {
      "extracted_data": FRESH,
      "extraction_model": "gemma",
      "extracted_at": T2,
      "model_reading": {"extracted_data": MODEL, "extraction_model": "claude-sonnet", "extracted_at": T1},
    }
    assert model_reading_to_keep(row) == {"extracted_data": FRESH, "extraction_model": "gemma", "extracted_at": T2}

  def test_keeps_nothing_when_no_model_ever_read_the_document(self) -> None:
    assert model_reading_to_keep({"extracted_data": None, "extraction_model": "skipped:no_ai_entitlement", "extracted_at": T1}) is None
    assert model_reading_to_keep({"extracted_data": MODEL, "extraction_model": "failed:no_raw_text", "extracted_at": T1}) is None
    assert model_reading_to_keep({"extracted_data": None, "extraction_model": None, "extracted_at": None}) is None


class TestModelReadingOf:
  def test_reads_the_rows_own_reading_while_no_correction_was_made(self) -> None:
    row = {"extracted_data": MODEL, "extraction_model": "claude-sonnet", "extracted_at": T1}
    assert model_reading_of(row) == {"extracted_data": MODEL, "extraction_model": "claude-sonnet", "extracted_at": T1}

  def test_reads_the_kept_copy_over_a_corrected_row(self) -> None:
    row = {
      "extracted_data": PERSON,
      "extraction_model": "claude-sonnet",
      "extracted_at": T1,
      "model_reading": {"extracted_data": MODEL, "extraction_model": "claude-sonnet", "extracted_at": T1},
    }
    reading = model_reading_of(row)
    assert reading is not None
    assert reading["extracted_data"] is MODEL

  def test_ignores_a_stale_copy_and_reads_the_newer_extraction_on_the_row(self) -> None:
    row = {
      "extracted_data": FRESH,
      "extraction_model": "gemma",
      "extracted_at": T2,
      "model_reading": {"extracted_data": MODEL, "extraction_model": "claude-sonnet", "extracted_at": T1},
    }
    assert model_reading_of(row) == {"extracted_data": FRESH, "extraction_model": "gemma", "extracted_at": T2}

  def test_answers_none_when_only_a_person_read_it_or_for_no_row_at_all(self) -> None:
    assert model_reading_of({"extracted_data": PERSON, "extraction_model": "skipped:no_ai_entitlement", "extracted_at": T1}) is None
    assert model_reading_of(None) is None
    reading = model_reading_of({"extracted_data": MODEL, "extraction_model": "claude-sonnet", "model_reading": "garbage"})
    assert reading is not None
    assert reading["extracted_data"] == MODEL
