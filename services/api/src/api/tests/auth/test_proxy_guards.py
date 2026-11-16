"""Port of tests/proxy.test.ts: the two 503 guards at the top of Accounted's src/proxy.ts.

'supabase environment proxy guard' (5 cases) is dropped as Supabase/Next plumbing (PLAN 6.1): it refused requests
when the NEXT_PUBLIC_SUPABASE_URL/ANON_KEY build-time values (or their Docker sentinels) were missing from the
bundle. Fortknox has no such values; api.settings refuses to boot in production without the Auth0 configuration, so
a misconfigured deployment never serves (DECISIONS 2026-11-16, auth.api.03).

'production white-label proxy guard': the matcher case runs against the proxy matcher Fortknox kept
(api.auth.proxy_csp.proxy_matches). The guard's other 12 cases (its verdict per host and backend, and the empty
no-store 503 with the `white_label_backend_guard` log) are dropped with their subject,
src/lib/domains/production-white-label-backend.ts (DECISIONS 2026-11-16 tenancy.api.04): it pinned Accounted's own
production Supabase host and Vercel project id, and Fortknox has neither Supabase nor Vercel (PLAN 1 Hosting).
"""

import pytest
from api.auth.proxy_csp import proxy_matches


class TestProductionWhiteLabelProxyGuard:
  @pytest.mark.parametrize("pathname", ["/login", "/auth/callback", "/api/health"])
  def test_covers_the_application_request_path(self, pathname: str) -> None:
    assert proxy_matches(pathname) is True
