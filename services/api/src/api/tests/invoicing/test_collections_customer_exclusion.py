"""Port of the gate case of src/lib/collections/__tests__/customer-exclusion.test.ts; the other two are web only
(apps/web/src/lib/collections/customer-exclusion.test.ts)."""

from typing import Any

import pytest
from api.invoices.collections_flags import (
  NO_COLLECTION_OBLIGATIONS,
  CollectionsConnectionFacts,
  CollectionsEnv,
  CollectionsGateFacts,
  collections_gate,
  collections_start_state,
  read_collections_env,
)

COMPANY = "11111111-1111-4111-8111-111111111111"
# customerExclusionOffered in apps/web/src/lib/collections/customer-exclusion.ts: the start states the customer page shows the mark in.
OFFERED_STATES = ("activate", "ready")


def connection(**overrides: Any) -> CollectionsConnectionFacts:
  base: Any = {
    "route": "connect",
    "state": "active",
    "subStatus": None,
    "health": "ok",
    "distributionEnabled": False,
    "ladderMode": "off",
    "displayName": "Acme Inkasso",
  }
  return {**base, **overrides}  # type: ignore[typeddict-item]


def facts(**overrides: Any) -> CollectionsGateFacts:
  base: Any = {"companyId": COMPANY, "capability": True, "sandbox": False, "connection": None, "obligations": NO_COLLECTION_OBLIGATIONS}
  return {**base, **overrides}  # type: ignore[typeddict-item]


def on(**overrides: Any) -> CollectionsEnv:
  env: Any = read_collections_env({"COLLECTIONS_ENABLED": "1", "COLLECTIONS_PILOT_COMPANIES": COMPANY})
  return {**env, **overrides}  # type: ignore[typeddict-item]


ENVS = {"dark": read_collections_env({}), "pilot": on(), "another_pilot": on(pilot=frozenset({"other"})), "ladder": on(ladderEnabled=True)}
FACTS = {
  "not_connected": facts(),
  "no_capability": facts(capability=False),
  "active": facts(connection=connection()),
  "needs_setup": facts(connection=connection(state="needs_setup")),
  "sandbox": facts(capability=False, sandbox=True, connection=connection(route="fake")),
}


@pytest.mark.parametrize("env", ENVS.values(), ids=ENVS)
@pytest.mark.parametrize("given", FACTS.values(), ids=FACTS)
def test_the_customer_page_agrees_with_the_route_gate_in_every_state(env: CollectionsEnv, given: CollectionsGateFacts) -> None:
  assert collections_gate("customer_exclusion", given, env)["allowed"] is (collections_start_state(given, env) in OFFERED_STATES)
