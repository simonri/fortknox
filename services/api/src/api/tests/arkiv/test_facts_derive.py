"""Port of src/lib/arkiv/facts/__tests__/derive.test.ts."""

from typing import Any

from api.arkiv.facts.derive import FactDraft, derive_facts
from api.arkiv.predicates import FIELD_PREDICATES, PREDICATES, has_fact_predicates, predicate_def
from api.documents.extract.schemas import SCHEMAS


def payload(fields: dict[str, Any], pages: dict[str, int] | None = None) -> dict[str, Any]:
  return {name: {"value": value, "normalized": value, "page": (pages or {}).get(name, 1), "quote": f"q {name}"} for name, value in fields.items()}


class TestPredicates:
  def test_map_only_fields_of_the_schema_to_predicates_of_the_vocabulary_on_the_right_subject(self) -> None:
    for schema_type, mapping in FIELD_PREDICATES.items():
      fields = {f["name"] for f in SCHEMAS[schema_type]["fields"]}
      subject = "agreement" if schema_type.startswith("agreement.") else "company"
      for m in mapping:
        assert {m["field"], m.get("validFromField", m["field"]), m.get("validToField", m["field"])} <= fields, (schema_type, m)
        assert PREDICATES[m["predicate"]].subject == subject, (schema_type, m)
    assert has_fact_predicates("agreement.loan")
    assert not has_fact_predicates("receipt")
    assert not has_fact_predicates(None)
    definition = predicate_def("vat_period")
    assert definition and definition.label == "Momsperiod"
    assert predicate_def("shoe_size") is None


class TestDeriveFacts:
  def test_turns_a_registreringsbevis_into_company_facts_each_citing_its_page(self) -> None:
    fields = {"company_name": "Exempelbolaget AB", "org_number": "5560167452", "share_capital": 25000, "auditor": "Ingen revisor"}
    facts = derive_facts(schema_type="registration.bolagsverket", payload=payload(fields, {"share_capital": 2}), review_fields=[])
    assert [f.predicate for f in facts] == ["legal_name", "org_number", "share_capital", "auditor"]
    evidence = {"field": "share_capital", "page": 2, "quote": "q share_capital"}
    assert facts[2] == FactDraft("company", "share_capital", 25000, "25000", True, None, None, evidence)

  def test_dates_a_skatteverket_registration_from_its_own_from_date_and_leaves_reviewed_fields_out(self) -> None:
    fields = {"f_skatt": "approved", "f_skatt_from": "2025-11-07", "vat_registered": "yes", "vat_from": "2025-11-07", "vat_period": "helt beskattningsår"}
    facts = derive_facts(schema_type="decision.skatteverket", payload=payload(fields), review_fields=["vat_period"])
    assert [(f.predicate, f.valid_from) for f in facts] == [("f_skatt", "2025-11-07"), ("vat_registered", "2025-11-07")]

  def test_turns_an_agreement_record_into_agreement_facts_and_renames_the_amount_fields(self) -> None:
    fields = {"landlord_name": "Kvarnen AB", "monthly_rent": 12500, "rent_currency": "SEK", "notice_months": 9}
    facts = derive_facts(schema_type="agreement.rental", payload=payload(fields), review_fields=[])
    assert [(f.subject_kind, f.predicate, f.value) for f in facts] == [
      ("agreement", "counterparty_name", "Kvarnen AB"),
      ("agreement", "notice_months", 9),
      ("agreement", "amount", 12500),
      ("agreement", "currency", "SEK"),
    ]

  def test_asserts_nothing_for_a_schema_without_predicates(self) -> None:
    assert derive_facts(schema_type="generic", payload=payload({"total_amount": 5}), review_fields=[]) == []
