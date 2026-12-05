"""Parity pins for the tenancy (and onboarding, workspace) values auth.api.01, auth.api.03 and auth.delta.03 copied into
the owners' service modules (RULINGS ruling 1)."""

from api.companies.no_company_routes import ACCOUNT_DELETION_PATH, FORMATION_PATH, NO_COMPANY_DASHBOARD_PATHS, is_formation_path, is_no_company_dashboard_path
from api.companies.service import MULTI_USER_GRACE_DAYS, BrandLookupFailedError
from api.onboarding.service import BOOKS_GATE_COOKIE
from api.workspace.legal import LEGAL_PATHS


def test_brand_lookup_failed_error_matches_trusted_app_origin_ts() -> None:
  # trusted-app-origin.ts: code 'TRANSIENT_ERROR', status 503, message `brand lookup failed for host ${host}`.
  error = BrandLookupFailedError("app.partner.se")
  assert (error.code, error.status, error.host, str(error)) == ("TRANSIENT_ERROR", 503, "app.partner.se", "brand lookup failed for host app.partner.se")


def test_multi_user_grace_days_matches_multi_user_state_ts() -> None:
  # multi-user-state.ts: export const MULTI_USER_GRACE_DAYS = 20
  assert MULTI_USER_GRACE_DAYS == 20


def test_books_gate_cookie_matches_books_gate_ts() -> None:
  # books-gate.ts: export const BOOKS_GATE_COOKIE = 'gnubok-books-gate'
  assert BOOKS_GATE_COOKIE == "gnubok-books-gate"


def test_no_company_routes_match_no_company_routes_ts() -> None:
  # src/lib/company/no-company-routes.ts at f55bc8614 (auth.delta.03): ACCOUNT_DELETION_PATH '/settings/security',
  # NO_COMPANY_DASHBOARD_PATHS ['/settings/account', ACCOUNT_DELETION_PATH], FORMATION_PATH '/starta-bolag', and the
  # two predicates: the path itself or below it.
  assert ACCOUNT_DELETION_PATH == "/settings/security"
  assert NO_COMPANY_DASHBOARD_PATHS == ("/settings/account", "/settings/security")
  assert FORMATION_PATH == "/starta-bolag"
  assert [is_no_company_dashboard_path(p) for p in ("/settings/account", "/settings/security/x", "/settings/accounts", "/settings")] == [
    True,
    True,
    False,
    False,
  ]
  assert [is_formation_path(p) for p in ("/starta-bolag", "/starta-bolag/steg", "/starta-bolaget")] == [True, True, False]


def test_legal_paths_match_legal_documents_ts() -> None:
  # src/lib/legal/documents.ts at f55bc8614: LEGAL_PATHS is each LEGAL_DOCUMENTS path and its previousVersionPaths, in
  # declaration order (terms, privacy, dpa, subprocessors).
  assert LEGAL_PATHS == ("/terms", "/terms/2026-10-22", "/privacy", "/dpa", "/subprocessors")
