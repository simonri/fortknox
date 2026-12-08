"""Parity pins of events.delta.01 (recorded by docs/port/tools/parity/record_events_delta01.py from
events_delta01_oracle.ts): the invoicing-only role values the chunk copied into auth's package as typed stubs
(ruling 1) and roleAllowsScope over every role and scope pair the events feed can meet."""


def test_invoicer_role_values_match_the_ts(parity_fixture) -> None:
  from api.auth import invoicer_role

  expected = parity_fixture("events/invoicer_role.expected.json.gz").cases[0].result
  assert {"INVOICER_ROLE": invoicer_role.INVOICER_ROLE, "INVOICER_API_SCOPES": list(invoicer_role.INVOICER_API_SCOPES)} == expected


def test_role_allows_scope_matches_the_ts(parity_fixture) -> None:
  from api.auth.invoicer_role import role_allows_scope

  fixture = parity_fixture("events/role_allows_scope.expected.json.gz")
  assert len(fixture.cases) == 104
  for case in fixture.cases:
    role, scope = case.args
    assert role_allows_scope(role, scope) is case.result, case.args
