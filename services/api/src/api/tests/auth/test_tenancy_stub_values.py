"""Parity pins for the tenancy (and onboarding) values auth.api.01 and auth.api.03 copied into the owners' service
modules (RULINGS ruling 1)."""

from api.companies.service import MULTI_USER_GRACE_DAYS, BrandLookupFailedError
from api.onboarding.service import BOOKS_GATE_COOKIE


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
