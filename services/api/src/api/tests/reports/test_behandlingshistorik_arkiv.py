"""Port of src/lib/reports/__tests__/behandlingshistorik-arkiv.test.ts."""

from typing import Any

from api.reports.behandlingshistorik_other import arkiv_activity_events, company_fact_events
from api.reports.behandlingshistorik_types import BEHANDLINGSHISTORIK_CATEGORIES, BEHANDLINGSHISTORIK_CATEGORY_LABELS
from api.tests.reports.behandlingshistorik_rows import USER_ACTOR, has


class TestArkivInTheBehandlingshistorik:
  def test_is_a_category_of_its_own_with_a_label(self) -> None:
    assert "arkiv" in BEHANDLINGSHISTORIK_CATEGORIES
    assert BEHANDLINGSHISTORIK_CATEGORY_LABELS["arkiv"] == "Arkiv"

  def test_shows_a_fact_when_recorded_when_replaced_and_when_deprecated(self) -> None:
    def events(id_: str, sys_from: str, **values: Any) -> Any:
      row = {
        "id": id_,
        "predicate": "vat_period",
        "value_text": "kvartal",
        "sys_from": sys_from,
        "sys_to": None,
        "rank": "normal",
        "deprecation_reason": None,
        "supersedes_id": None,
        "source_kind": "extraction",
        "approved_by_user_id": None,
        "rationale": None,
        **values,
      }
      return company_fact_events(row, lambda predicate: {"vat_period": "Momsperiod"}.get(predicate, predicate))

    [recorded] = events("f1", "2026-09-15T08:00:00Z")
    assert has(recorded, id="fact:f1", category="arkiv", code="fact.recorded", event="Faktum fastställt", object="Momsperiod: kvartal")
    assert has(recorded, details=["läst ur dokument"], actor={"type": "system", "user_id": None, "actor_label": "Arkiv"})
    approved = {"source_kind": "agent", "approved_by_user_id": "user-1", "rationale": "Beslutet säger kvartal."}
    [replaced] = events("f2", "2026-09-16T08:00:00Z", supersedes_id="f1", **approved)
    assert has(replaced, code="fact.superseded", event="Faktum ersatt", actor=USER_ACTOR)
    assert replaced["details"] == ["föreslaget av agent, godkänt av person", "Beslutet säger kvartal."]
    withdrawn = events("f2", "2026-09-16T08:00:00Z", sys_to="2026-09-17T08:00:00Z", rank="deprecated", deprecation_reason="fel sida")
    assert [event["code"] for event in withdrawn] == ["fact.recorded", "fact.deprecated"]
    assert has(withdrawn[1], occurred_at="2026-09-17T08:00:00.000Z", details=["fel sida"])

  def test_dates_a_schema_and_a_software_version_by_their_first_use_for_the_company(self) -> None:
    def run(id_: str, version: int, models: list[str], started_at: str) -> dict[str, Any]:
      schema = {"schema_type": "agreement.loan", "schema_version": version, "model_ids": models}
      return {"id": id_, **schema, "started_at": started_at, "agent_name": "arkiv.extract", "agent_version": str(version)}

    events = arkiv_activity_events(
      [
        run("a2", 1, ["sonnet", "haiku"], "2026-09-16T10:00:00Z"),
        run("a1", 1, ["sonnet", "haiku"], "2026-09-15T10:00:00Z"),
        run("a3", 2, ["sonnet"], "2026-10-01T10:00:00Z"),
      ]
    )
    assert [(e["code"], e["object"], e["occurred_at"]) for e in events] == [
      ("arkiv.schema_in_use", "agreement.loan version 1", "2026-09-15T10:00:00.000Z"),
      ("arkiv.agent_in_use", "arkiv.extract version 1", "2026-09-15T10:00:00.000Z"),
      ("arkiv.schema_in_use", "agreement.loan version 2", "2026-10-01T10:00:00.000Z"),
      ("arkiv.agent_in_use", "arkiv.extract version 2", "2026-10-01T10:00:00.000Z"),
    ]
    assert events[0]["details"] == ["Modeller: sonnet, haiku"]
