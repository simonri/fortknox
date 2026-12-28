"""Port of src/lib/auth/__tests__/invoicer-role.test.ts.

The source-tree guards read Fortknox's tree instead of Accounted's: a named route must be a route of the API app (its
path minus /api, a path parameter for `[id]`) whose endpoint is with_route_context's wrapper, and a named page a route
of the web app. "lets no scoped route open its own service-role client" has no counterpart: Fortknox has no
service-role client, every route runs on the request's company-scoped session (DECISIONS 2026-12-06).
"""

import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from api.app import app
from api.auth.invoicer_role import (
  INVOICER_API_SCOPES,
  INVOICER_HOME,
  INVOICER_PAGES,
  INVOICER_ROUTES,
  invoicer_page_redirect,
  invoicer_route_access,
  is_attest_role,
  is_bookkeeping_writer_role,
  is_invoicer_page_path,
  role_allows_scope,
)
from api.common import route_context
from fastapi.routing import APIRoute

ID = "7f3c2a10-1b2c-4d5e-8f90-123456789abc"
WEB_ROUTES = Path(__file__).resolve().parents[6] / "apps" / "web" / "src" / "routes"


def _api_routes() -> Iterator[tuple[str, APIRoute]]:
  """Every API route with its full path, through the routers FastAPI keeps as included-router branches."""
  for route in app.router.routes:
    if isinstance(route, APIRoute):
      yield route.path_format, route
    for context in getattr(route, "effective_route_contexts", list)():
      if isinstance(context.original_route, APIRoute):
        yield context.path_format, context.original_route


class TestTheInvoicerAllowlist:
  def test_is_exactly_this_list_of_routes(self) -> None:
    assert INVOICER_ROUTES == {
      "GET /api/invoices": "session",
      "POST /api/invoices": "scoped",
      "PATCH /api/invoices/[id]": "scoped",
      "DELETE /api/invoices/[id]": "scoped",
      "POST /api/invoices/[id]/send": "scoped",
      "POST /api/invoices/[id]/finalize": "scoped",
      "POST /api/invoices/[id]/mark-sent": "scoped",
      "GET /api/invoices/[id]/deliveries": "session",
      "GET /api/invoices/[id]/archived-pdf": "scoped",
      "POST /api/invoices/[id]/convert": "scoped",
      "POST /api/invoices/[id]/convert-to-order": "scoped",
      "POST /api/invoices/[id]/quote-status": "scoped",
      "GET /api/invoices/[id]/pdf": "scoped",
      "POST /api/invoices/preview-pdf": "scoped",
      "POST /api/invoices/preview-email": "scoped",
      "GET /api/invoices/next-number": "scoped",
      "GET /api/customers": "session",
      "POST /api/customers": "scoped",
      "GET /api/customers/[id]": "session",
      "PATCH /api/customers/[id]": "scoped",
      "DELETE /api/customers/[id]": "scoped",
      "GET /api/articles": "session",
      "POST /api/articles": "scoped",
      "GET /api/articles/[id]": "session",
      "PATCH /api/articles/[id]": "scoped",
      "DELETE /api/articles/[id]": "scoped",
      "GET /api/sales-orders": "session",
      "POST /api/sales-orders": "scoped",
      "GET /api/sales-orders/[id]": "session",
      "PATCH /api/sales-orders/[id]": "scoped",
      "DELETE /api/sales-orders/[id]": "scoped",
      "POST /api/sales-orders/[id]/transition": "scoped",
      "POST /api/sales-orders/[id]/create-invoice": "scoped",
      "GET /api/settings": "session",
      "POST /api/vat/validate": "session",
      "GET /api/currency/rate": "session",
      # Fortknox-only: what the list pages read through supabase-js (api.invoices.list_reads).
      "GET /api/invoices/list-rows": "session",
      "GET /api/invoices/deduction-facts": "session",
      "GET /api/invoices/register-facts": "session",
      "GET /api/invoices/collection-cases": "session",
      "GET /api/invoices/register-coverage": "session",
      # Fortknox-only: what the invoice page read through supabase-js (api.invoices.detail_reads).
      "GET /api/invoices/[id]": "session",
      "GET /api/invoices/[id]/related": "session",
      "GET /api/invoices/[id]/reminders": "session",
      "GET /api/invoices/[id]/payments": "session",
      "GET /api/invoices/[id]/payment-vouchers": "session",
      "GET /api/invoices/[id]/rot-rut-payout-items": "session",
      "GET /api/invoices/count": "session",
      "GET /api/invoices/deduction-history": "session",
      "POST /api/invoices/editor/voucher-preview": "session",
      "POST /api/invoices/send-proposal": "session",
    }

  def test_is_exactly_this_list_of_pages_and_scopes(self) -> None:
    assert INVOICER_HOME == "/invoices"
    assert INVOICER_PAGES == (
      "/invoices",
      "/invoices/new",
      "/invoices/[id]",
      "/invoices/[id]/edit",
      "/quotes",
      "/customers",
      "/customers/[id]",
      "/articles",
      "/articles/[id]",
      "/sales-orders",
      "/sales-orders/new",
      "/sales-orders/[id]",
      "/sales-orders/[id]/edit",
      "/settings/account",
    )
    assert sorted(INVOICER_API_SCOPES) == [
      "articles:read",
      "articles:write",
      "customers:read",
      "customers:write",
      "invoices:draft",
      "invoices:read",
      "invoices:write",
    ]

  def test_names_only_routes_that_exist_and_go_through_with_route_context(self) -> None:
    served: dict[tuple[str, str], list[Callable[..., Any]]] = {}
    for path, route in _api_routes():
      for method in route.methods:
        served.setdefault((method, re.sub(r"\{[^}]+\}", "[id]", path)), []).append(route.endpoint)
    missing = set()
    for key in INVOICER_ROUTES:
      endpoints = served.get((key.split(" ")[0], key.split(" ")[1].removeprefix("/api")))
      if not endpoints:
        missing.add(key)
        continue
      for endpoint in endpoints:
        assert endpoint.__code__.co_filename == route_context.__file__, key
    # Routes whose owner chunk has not landed yet (vat's validate).
    assert missing <= {"POST /api/vat/validate"}

  def test_stays_out_of_the_books(self) -> None:
    forbidden = re.compile(
      r"^/api/(salary|payslip|agi|bookkeeping|transactions|bank|reports|documents|arkiv|export|import|events|webhooks|v1|agent|supplier-invoices|payments|reconciliation|skatteverket|vat/(?!validate))"
    )
    for key in INVOICER_ROUTES:
      assert not forbidden.match(key.split(" ")[1]), key
    for page in INVOICER_PAGES:
      assert not re.match(r"^/(salary|bookkeeping|transactions|reports|arkiv|payments|supplier-invoices|kpi|chat)", page), page

  def test_names_only_pages_that_exist(self) -> None:
    def exists(page: str) -> bool:
      # TanStack Router's file routes under _app: `[id]` is `$<param>`, a page is `<path>.tsx` or `<path>/index.tsx`.
      parts = page.strip("/").split("/")
      folder = WEB_ROUTES / "_app"
      for part in parts[:-1]:
        matches = [p for p in folder.iterdir() if p.is_dir() and (p.name == part or (part == "[id]" and p.name.startswith("$")))]
        if not matches:
          return False
        folder = matches[0]
      last = parts[-1]
      candidates = [p for p in folder.iterdir() if (p.stem == last if last != "[id]" else p.stem.startswith("$"))]
      return any(p.suffix == ".tsx" or (p.is_dir() and any((p / n).exists() for n in ("index.tsx", "route.tsx"))) for p in candidates)

    missing = [page for page in INVOICER_PAGES if not exists(page)]
    assert missing == []


class TestInvoicerRouteAccess:
  def test_matches_method_and_path_with_a_uuid_for_id(self) -> None:
    assert invoicer_route_access("POST", f"/api/invoices/{ID}/send") == "scoped"
    assert invoicer_route_access("post", f"/api/invoices/{ID}/send") == "scoped"
    assert invoicer_route_access("GET", "/api/invoices") == "session"
    assert invoicer_route_access("GET", f"/api/customers/{ID}") == "session"
    assert invoicer_route_access("GET", "/api/invoices/next-number") == "scoped"

  def test_reaches_its_own_invoice_from_draft_to_sent(self) -> None:
    assert invoicer_route_access("POST", f"/api/invoices/{ID}/finalize") == "scoped"
    assert invoicer_route_access("POST", f"/api/invoices/{ID}/mark-sent") == "scoped"
    assert invoicer_route_access("GET", f"/api/invoices/{ID}/deliveries") == "session"
    assert invoicer_route_access("GET", f"/api/invoices/{ID}/archived-pdf") == "scoped"
    assert invoicer_route_access("GET", f"/api/invoices/{ID}/finalize") is None
    assert invoicer_route_access("POST", f"/api/invoices/{ID}/deliveries") is None
    assert invoicer_route_access("POST", f"/api/invoices/{ID}/archived-pdf") is None
    assert invoicer_route_access("GET", f"/api/invoices/{ID}/deliveries/{ID}") is None

  @pytest.mark.parametrize(
    ("method", "path"),
    [
      ("POST", f"/api/invoices/{ID}/mark-paid"),
      ("POST", f"/api/invoices/{ID}/book"),
      ("POST", f"/api/invoices/{ID}/cancel"),
      ("POST", f"/api/invoices/{ID}/resend"),
      ("POST", f"/api/invoices/{ID}/send-payment-confirmation"),
      ("POST", f"/api/invoices/{ID}/refresh-exchange-rate"),
      ("GET", f"/api/invoices/{ID}/attachments"),
      ("POST", f"/api/invoices/{ID}/attachments"),
      ("GET", f"/api/invoices/{ID}/underlag"),
      ("POST", f"/api/invoices/{ID}/underlag"),
      ("GET", f"/api/invoices/{ID}/rot-rut"),
      ("GET", f"/api/invoices/{ID}/peppol"),
      ("POST", f"/api/invoices/{ID}/peppol/send"),
      ("GET", f"/api/invoices/{ID}/peppol/deliveries"),
      ("GET", f"/api/invoices/{ID}/digital-mailbox"),
      ("POST", f"/api/invoices/{ID}/digital-mailbox/send"),
      ("GET", f"/api/invoices/{ID}/collection"),
      ("GET", f"/api/invoices/{ID}/customer-loss"),
      ("GET", f"/api/documents/{ID}/inline"),
      ("GET", "/api/documents"),
      ("GET", "/api/bookkeeping/accounts"),
      ("GET", "/api/import/sie/holds"),
      ("GET", "/api/reminders/overview"),
      ("GET", "/api/cash-accounts/payee-defaults"),
    ],
  )
  def test_still_stops_at_the_payment_the_books_and_the_document_archive(self, method: str, path: str) -> None:
    assert invoicer_route_access(method, path) is None

  def test_refuses_everything_else(self) -> None:
    assert invoicer_route_access("GET", f"/api/salary/runs/{ID}/underlag/pdf") is None
    assert invoicer_route_access("POST", f"/api/invoices/{ID}/mark-paid") is None
    assert invoicer_route_access("POST", f"/api/invoices/{ID}/link-to-voucher") is None
    assert invoicer_route_access("GET", f"/api/invoices/{ID}/voucher-candidates") is None
    assert invoicer_route_access("GET", "/api/events") is None
    assert invoicer_route_access("GET", "/api/transactions") is None
    assert invoicer_route_access("PUT", "/api/settings") is None
    assert invoicer_route_access("DELETE", "/api/invoices/autogiro") is None
    assert invoicer_route_access("PATCH", "/api/invoices/not-a-uuid") is None
    assert invoicer_route_access("POST", f"/api/invoices/{ID}/send/extra") is None
    # JS `$` never matches before a trailing newline.
    assert invoicer_route_access("GET", "/api/invoices\n") is None


class TestIsInvoicerPagePath:
  def test_opens_the_invoicing_pages_and_nothing_else(self) -> None:
    assert is_invoicer_page_path("/invoices")
    assert is_invoicer_page_path(f"/invoices/{ID}")
    assert is_invoicer_page_path(f"/invoices/{ID}/edit")
    assert is_invoicer_page_path("/quotes")
    assert is_invoicer_page_path("/settings/account")
    for path in ("/", "/invoices/autogiro", "/invoices/settlements", "/salary", "/bookkeeping", "/settings/members"):
      assert not is_invoicer_page_path(path), path


class TestInvoicerPageRedirect:
  def test_sends_an_invoicer_from_any_other_page_to_the_invoices(self) -> None:
    for path in ("/", "/inkorg", "/settings/anpassa", "/invoices/autogiro", ""):
      assert invoicer_page_redirect("invoicer", path) == INVOICER_HOME

  def test_lets_an_invoicer_stay_on_the_invoicing_pages_so_the_redirect_cannot_loop(self) -> None:
    for path in (INVOICER_HOME, f"/invoices/{ID}/edit", "/customers", "/settings/account"):
      assert invoicer_page_redirect("invoicer", path) is None

  def test_never_moves_any_other_role(self) -> None:
    for role in ("owner", "admin", "member", "viewer", "", None):
      assert invoicer_page_redirect(role, "/") is None
      assert invoicer_page_redirect(role, "/salary") is None


class TestRoleAllowsScope:
  def test_leaves_every_other_role_to_its_key_scopes(self) -> None:
    for role in ("owner", "admin", "member", "viewer", None):
      assert role_allows_scope(role, "payroll:read")
      assert role_allows_scope(role, None)
      assert role_allows_scope(role, "authenticated")

  def test_limits_the_invoicer_to_customers_invoices_and_articles(self) -> None:
    assert role_allows_scope("invoicer", "invoices:write")
    assert role_allows_scope("invoicer", "customers:read")
    assert role_allows_scope("invoicer", "articles:write")
    for scope in ("payroll:read", "reports:read", "transactions:read", "documents:read", "events:read", "webhooks:manage", "authenticated", None):
      assert not role_allows_scope("invoicer", scope), scope  # type: ignore[arg-type]


class TestRolePredicates:
  def test_is_bookkeeping_writer_role_is_owner_admin_and_member(self) -> None:
    assert [r for r in ("owner", "admin", "member", "viewer", "invoicer") if is_bookkeeping_writer_role(r)] == ["owner", "admin", "member"]

  def test_is_attest_role_is_those_who_keep_the_books_and_viewer_never_invoicer(self) -> None:
    roles = ("owner", "admin", "member", "viewer", "invoicer", None)
    assert [r for r in roles if is_attest_role(r)] == ["owner", "admin", "member", "viewer"]
