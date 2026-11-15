"""Parity pins for the tenancy values auth.api.01 copied into api.companies.service (RULINGS ruling 1)."""

from api.companies.service import BrandLookupFailedError


def test_brand_lookup_failed_error_matches_trusted_app_origin_ts() -> None:
  # trusted-app-origin.ts: code 'TRANSIENT_ERROR', status 503, message `brand lookup failed for host ${host}`.
  error = BrandLookupFailedError("app.partner.se")
  assert (error.code, error.status, error.host, str(error)) == ("TRANSIENT_ERROR", 503, "app.partner.se", "brand lookup failed for host app.partner.se")
