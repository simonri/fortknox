"""Port of src/lib/links/__tests__/link-basis.test.ts (16 cases). Every door, scope and evidence is also pinned against
Node (parity/bookkeeping/test_parity_bookkeeping_api17_part2.py)."""

import json

import pytest
from api.agent import commit_scope
from api.bookkeeping.actor_context import CommitActor, CommitActorType, run_with_actor
from api.bookkeeping.link_basis import (
  LINK_BASES,
  MAX_LINK_EVIDENCE_BYTES,
  LinkBasisColumns,
  LinkScope,
  ReadLinkBasis,
  clean_evidence,
  is_link_basis,
  link_basis_for_reconciliation_method,
  read_link_basis,
  resolve_link_basis,
)
from api.bookkeeping.link_stamp import link_basis_columns, link_basis_columns_for

OP_ID = "6f1c2a5e-3b7d-4c1a-9e2f-0a1b2c3d4e5f"


class TestResolveLinkBasis:
  def test_keeps_a_persons_pairing_as_named_in_a_persons_request(self) -> None:
    assert resolve_link_basis("user_confirmed", None, LinkScope(None, "user")) == {"link_basis": "user_confirmed", "link_evidence": None}
    assert resolve_link_basis("user_created", None, LinkScope(None)) == {"link_basis": "user_created", "link_evidence": None}

  def test_records_an_approval_of_a_staged_pairing_as_agent_proposed_user_approved_naming_the_operation(self) -> None:
    for door in ("user_confirmed", "user_created"):
      assert resolve_link_basis(door, {"score": 0.9}, LinkScope(OP_ID, "api_key")) == {
        "link_basis": "agent_proposed_user_approved",
        "link_evidence": {"score": 0.9, "pending_operation_id": OP_ID},
      }

  def test_records_a_direct_write_by_a_machine_credential_as_client_asserted(self) -> None:
    for actor in ("api_key", "mcp_oauth", "service_account", "agent_chat"):
      assert resolve_link_basis("user_confirmed", None, LinkScope(None, actor))["link_basis"] == "client_asserted"

  def test_records_a_person_shaped_door_on_a_cron_or_system_run_as_system_derived(self) -> None:
    assert resolve_link_basis("user_created", None, LinkScope(None, "cron"))["link_basis"] == "system_derived"
    assert resolve_link_basis("user_created", None, LinkScope(None, "system"))["link_basis"] == "system_derived"

  def test_keeps_a_rule_a_rule_wherever_it_runs_recording_an_approval_as_evidence(self) -> None:
    evidence = {"rule_id": "auto_reference", "reference": "12345"}
    assert resolve_link_basis("rule_ocr_reference", evidence, LinkScope(None, "api_key")) == {
      "link_basis": "rule_ocr_reference",
      "link_evidence": evidence,
    }
    assert resolve_link_basis("rule_amount_date", None, LinkScope(OP_ID, "user")) == {
      "link_basis": "rule_amount_date",
      "link_evidence": {"pending_operation_id": OP_ID},
    }

  def test_keeps_import_carried_over_and_system_derived_as_named(self) -> None:
    assert resolve_link_basis("import_carried_over", None, LinkScope(None, "api_key"))["link_basis"] == "import_carried_over"
    assert resolve_link_basis("system_derived", None, LinkScope(OP_ID, "user")) == {
      "link_basis": "system_derived",
      "link_evidence": {"pending_operation_id": OP_ID},
    }


@pytest.mark.asyncio
class TestLinkBasisColumnsReadsTheRequestScope:
  async def test_outside_any_scope_the_door_basis(self) -> None:
    assert link_basis_columns("user_confirmed") == {"link_basis": "user_confirmed", "link_evidence": None}

  @pytest.mark.needs_stub("api.agent.commit_scope.run_in_operation_commit")
  async def test_inside_an_approval_whoever_relays_it_agent_proposed_user_approved_with_the_operation_id(self) -> None:
    async def stamp() -> LinkBasisColumns:
      return link_basis_columns("user_confirmed")

    stamped = await run_with_actor(CommitActor("mcp_oauth", label="Claude"), lambda: commit_scope.run_in_operation_commit(OP_ID, stamp))
    assert stamped == {"link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": OP_ID}}

  async def test_names_the_operation_the_commit_scope_answers(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(commit_scope, "committing_operation_id", lambda: OP_ID)
    stamped = await self.stamped_as("mcp_oauth", "user_confirmed")
    assert stamped == {"link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": OP_ID}}

  async def test_on_an_api_key_outside_an_approval_client_asserted(self) -> None:
    assert (await self.stamped_as("api_key", "user_created"))["link_basis"] == "client_asserted"

  async def test_in_a_persons_session_the_door_basis(self) -> None:
    evidence = {"rule_id": "auto_exact", "score": 0.95}
    assert await self.stamped_as("user", "user_confirmed", evidence) == {"link_basis": "user_confirmed", "link_evidence": evidence}

  @staticmethod
  async def stamped_as(actor: CommitActorType, basis: str, evidence: dict[str, object] | None = None) -> LinkBasisColumns:
    async def stamp() -> LinkBasisColumns:
      return link_basis_columns_for({"basis": basis, "evidence": evidence})  # type: ignore[typeddict-item]

    return await run_with_actor(CommitActor(actor), stamp)


class TestEvidence:
  def test_keeps_only_the_documented_fields_valid_ones_and_answers_none_when_nothing_is_left(self) -> None:
    assert clean_evidence({}) is None
    assert clean_evidence({"rule_id": "auto_exact", "bogus": "x", "score": 7, "receipt_id": "not-a-uuid"}) == {"rule_id": "auto_exact"}
    assert clean_evidence({"score": 0.5, "reference": ""}) == {"score": 0.5}
    assert clean_evidence({"reference": None}) is None

  def test_stays_inside_the_database_cap(self) -> None:
    big = clean_evidence(
      {"rule_id": "r" * 120, "reference": "x" * 200, "score": 1, "receipt_id": OP_ID, "pending_operation_id": OP_ID, "source_system": "s" * 60}
    )
    assert big is not None and len(big) == 6
    assert len(json.dumps(big)) <= MAX_LINK_EVIDENCE_BYTES


class TestReadLinkBasis:
  def test_reads_a_recorded_basis_and_its_evidence(self) -> None:
    evidence = {"rule_id": "auto_exact", "score": 0.95}
    assert read_link_basis({"link_basis": "rule_amount_date", "link_evidence": evidence}) == ReadLinkBasis("rule_amount_date", evidence)  # type: ignore[arg-type]

  def test_reads_a_legacy_null_row_or_a_value_outside_the_vocabulary_as_unknown(self) -> None:
    unknown = ReadLinkBasis(basis=None, evidence=None)
    assert read_link_basis({"link_basis": None, "link_evidence": None}) == unknown
    assert read_link_basis({"link_basis": "guessed", "link_evidence": ["x"]}) == unknown
    assert read_link_basis(None) == unknown


class TestVocabulary:
  def test_is_closed_and_reserves_the_grant_basis(self) -> None:
    assert "agent_autonomous_within_grant" in LINK_BASES
    assert is_link_basis("user_confirmed")
    assert not is_link_basis("proven")

  def test_maps_the_reconciliation_matchers_methods(self) -> None:
    assert link_basis_for_reconciliation_method("auto_reference") == "rule_ocr_reference"
    for method in ("auto_exact", "auto_date_range", "auto_fuzzy", None):
      assert link_basis_for_reconciliation_method(method) == "rule_amount_date"
    assert link_basis_for_reconciliation_method("manual") == "user_confirmed"
