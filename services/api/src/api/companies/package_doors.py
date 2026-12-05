"""The routes that start new work in a package (port of src/lib/modules/package-doors.ts, tenancy.api.07).

Stub (PLAN 4.10): tenancy owns the port; with_route_context's package start gate (platform.delta.03) asks it on every
request. Until it lands no route is a package's start door, which is what the TS answers for a route outside its
table, so the gate (package_gate.package_start_refusal, a PortStub) is never reached: there is no package switch to
honor before tenancy ports it. Tracked as a stub by its row in docs/port/manifest/stubs/platform.csv.
"""


def start_package_for_session_request(method: str, pathname: str) -> str | None:
  """The package a cookie-session request starts new work in, or None (stub: None for every request)."""
  return None
