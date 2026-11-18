"""Tests of api.parties.party_api (port of src/lib/parties/party-api.ts). The TS file had no test of its own (its
callers' tests, the v1 supplier route and the MCP get_party tool, belong to those modules); these pin the mapping
from the dossier, the ?expand=party read against real rows and the pydantic schema.
"""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from api.common.zod import ZodValidationError, parse
from api.models.user import User
from api.parties.party_api import PartyForApi, expand_party, party_for_api
from api.tests.parties.conftest import insert_party, insert_row, insert_supplier
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def dossier(**party: Any) -> dict[str, Any]:
  pid = str(uuid4())
  return {
    "party": {
      "id": pid,
      "displayName": "Loopia",
      "legalName": "Loopia AB",
      "orgNumber": "556633-9304",
      "vatNumber": "SE556633930401",
      "country": "SE",
      "kind": "company",
      "status": "confirmed",
      "roles": {"supplierId": None, "customerId": None},
      "stats": None,
      **party,
    },
    "facts": [],
    "identities": [],
    "decisions": [],
  }


class TestPartyForApi:
  def test_maps_identity_roles_and_identities_to_snake_case(self) -> None:
    supplier = str(uuid4())
    d = dossier(roles={"supplierId": supplier, "customerId": None})
    d["identities"] = [
      {"id": "x", "scheme": "bankgiro", "value": "53170900", "status": "confirmed", "source": "bank", "firstSeen": None, "lastSeen": None, "seenCount": 4}
    ]
    out = party_for_api(d)
    assert out == {
      "id": d["party"]["id"],
      "display_name": "Loopia",
      "legal_name": "Loopia AB",
      "org_number": "556633-9304",
      "vat_number": "SE556633930401",
      "country": "SE",
      "kind": "company",
      "status": "confirmed",
      "roles": {"supplier_id": supplier, "customer_id": None},
      "registry": None,
      "ledger": None,
      "identities": [{"scheme": "bankgiro", "value": "53170900", "status": "confirmed", "seen_count": 4}],
    }
    PartyForApi.model_validate(out)

  def test_ledger_reads_the_stats_and_a_missing_dominant_account_is_null(self) -> None:
    stats = {"occurrences": 7, "expenseSek": 1234.5, "revenueSek": 0, "firstSeen": "2026-01-03", "lastSeen": "2026-10-02", "variants": ["LOOPIA"]}
    out = party_for_api(dossier(stats=stats))
    assert out["ledger"] == {
      "occurrences": 7,
      "expense_sek": 1234.5,
      "revenue_sek": 0,
      "first_seen": "2026-01-03",
      "last_seen": "2026-10-02",
      "dominant_account": None,
    }
    assert PartyForApi.model_validate(out).model_dump(mode="json")["ledger"]["revenue_sek"] == 0

  def test_registry_is_the_summary_of_the_scb_facts(self) -> None:
    d = dossier()
    d["facts"] = [
      {"field": "legal_name", "value": "Loopia AB", "source": "registry_scb", "fetchedAt": "2026-09-01T10:00:00+00:00"},
      {"field": "legal_name", "value": "Loopia", "source": "user", "fetchedAt": None},
    ]
    out = party_for_api(d)
    assert out["registry"] is not None
    assert out["registry"]["legal_name"] == "Loopia AB"
    assert out["registry"]["fetched_at"] == "2026-09-01T10:00:00+00:00"
    PartyForApi.model_validate(out)


class TestPartyForApiSchema:
  """PartyForApiSchema as Zod has it: z.number() is {type: number}, strings are not numbers, uuids stay the string."""

  def test_the_number_fields_are_json_schema_numbers(self) -> None:
    schema = PartyForApi.model_json_schema()
    defs = schema["$defs"]

    def resolved(prop: dict[str, Any]) -> dict[str, Any]:
      if "anyOf" in prop:
        prop = next(p for p in prop["anyOf"] if p != {"type": "null"})
      return defs[prop["$ref"].split("/")[-1]] if "$ref" in prop else prop

    ledger = defs["PartyLedger"]["properties"]
    for name in ("occurrences", "expense_sek", "revenue_sek"):
      assert resolved(ledger[name]) == {"type": "number"}, name
    assert resolved(defs["PartyIdentity"]["properties"]["seen_count"]) == {"type": "number"}
    workplaces = defs["PartyRegistry"]["properties"]["workplaces"]
    assert workplaces["anyOf"][1] == {"type": "null"} and resolved(workplaces) == {"type": "number"}

  def test_string_numbers_are_refused(self) -> None:
    out = party_for_api(dossier(stats={"occurrences": "3", "expenseSek": "1.5", "revenueSek": 0, "firstSeen": None, "lastSeen": None}))
    with pytest.raises(ZodValidationError) as e:
      parse(PartyForApi, out)
    assert sorted((i.code, tuple(i.path)) for i in e.value.issues) == [
      ("invalid_type", ("ledger", "expense_sek")),
      ("invalid_type", ("ledger", "occurrences")),
    ]

  def test_non_canonical_uuids_are_refused_and_a_valid_one_is_kept_as_is(self) -> None:
    braced = "{12345678-1234-1234-1234-123456789ABC}"
    for bad in (
      dossier(id=braced),
      dossier(roles={"supplierId": braced, "customerId": None}),
      dossier(roles={"supplierId": None, "customerId": "123456781234123412341234567890ab"}),
    ):
      with pytest.raises(ZodValidationError) as e:
        parse(PartyForApi, party_for_api(bad))
      assert [i.code for i in e.value.issues] == ["invalid_format"]
    upper = "12345678-1234-4234-8234-123456789ABC"
    parsed = PartyForApi.model_validate(party_for_api(dossier(id=upper, roles={"supplierId": upper, "customerId": None})))
    assert parsed.id == upper and parsed.roles.supplier_id == upper

  def test_amounts_are_decimal_in_the_parsed_object_and_numbers_on_the_wire(self) -> None:
    stats = {"occurrences": 7, "expenseSek": 1234.5, "revenueSek": 0.1, "firstSeen": None, "lastSeen": None}
    parsed = PartyForApi.model_validate(party_for_api(dossier(stats=stats)))
    assert parsed.ledger is not None
    assert parsed.ledger.expense_sek == Decimal("1234.5") and parsed.ledger.revenue_sek == Decimal("0.1")
    wire = parsed.model_dump(mode="json")["ledger"]
    assert wire["expense_sek"] == 1234.5 and wire["revenue_sek"] == 0.1


@pytest.mark.asyncio
class TestExpandParty:
  async def test_null_without_a_party_id_or_for_an_unknown_or_dismissed_party(self, session: AsyncSession, company: Any, user: User) -> None:
    assert await expand_party(session, company, None) is None
    assert await expand_party(session, company, "") is None
    assert await expand_party(session, company, str(uuid4())) is None
    dismissed = await insert_party(session, company, user.id, status="suggested", archived_at=datetime(2026, 9, 3, 10, tzinfo=UTC))
    assert await expand_party(session, company, str(dismissed)) is None

  async def test_the_party_behind_a_supplier_with_its_register_facts_and_identities(self, session: AsyncSession, company: Any, user: User) -> None:
    party = await insert_party(session, company, user.id, display_name="Webhallen", org_number="5565418455", kind="company", status="confirmed")
    supplier = await insert_supplier(session, company, user.id, party_id=party)
    await session.execute(
      text(
        "INSERT INTO party_facts (party_id, company_id, user_id, field, value, source, fetched_at) VALUES (:p, :c, :u, 'legal_name', '\"Webhallen Sverige AB\"'::jsonb, 'registry_scb', now())"
      ),
      {"p": party, "c": company, "u": user.id},
    )
    await insert_row(
      session, "party_identities", {"party_id": party, "company_id": company, "user_id": user.id, "scheme": "bankgiro", "value": "53170900", "source": "bank"}
    )
    out = await expand_party(session, company, str(party))
    assert out is not None
    assert out["id"] == str(party)
    assert out["display_name"] == "Webhallen"
    assert out["org_number"] == "5565418455"
    assert out["roles"] == {"supplier_id": str(supplier), "customer_id": None}
    assert out["registry"] is not None and out["registry"]["legal_name"] == "Webhallen Sverige AB"
    assert out["ledger"] is None
    assert [(i["scheme"], i["value"]) for i in out["identities"]] == [("bankgiro", "53170900")]
    PartyForApi.model_validate(out)

  async def test_another_companys_party_is_not_expanded(self, session: AsyncSession, company: Any, user: User) -> None:
    party = await insert_party(session, company, user.id)
    assert await expand_party(session, uuid4(), str(party)) is None


# ruff: noqa: E501 (fixtures keep one row per line)
